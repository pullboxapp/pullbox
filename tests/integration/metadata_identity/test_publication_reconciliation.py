"""Only evidence for the current verified identity can suggest a publication change."""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityEvidenceKind,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_identity import IdentityNamespace as Namespace
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.models import Issue, Publisher, Series
from pullbox.models.issue import IssueType
from pullbox.models.issue_edition import IssueEdition
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueProviderObservation,
    SeriesExternalIdentity,
    SeriesProviderObservation,
)
from pullbox.models.publication import PublicationClassification
from pullbox.providers.metadata.locg import EditionDetail, IssueDetails, Publication
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import EditionChoices, ProviderIssueRead, ProviderSeriesRead
from pullbox.schemas.publication import PublicationFacts, PublicationRead
from pullbox.services import publication_apply
from pullbox.services.editor_observations import Binding
from pullbox.services.locg_cache import LocgStore
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.publication_classification import (
    classification,
    fill_missing,
    import_publications,
    record_locg_issue,
    record_series,
)
from pullbox.services.publication_evidence import Catalogs, Evidence
from pullbox.services.publication_reconciliation import Record, _compare, preview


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


async def test_page_reads_publication_inputs_in_batches(identity_probe_db):
    engine, factory, _ = identity_probe_db
    async with factory.begin() as db:
        for i in range(20):
            series = Series(title=f"Series {i}", sort_title=f"Series {i}")
            db.add(series)
            await db.flush()
            db.add(Issue(series_id=series.id, issue_number=1, issue_type=IssueType.ANNUAL))
    statements = []

    def capture(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with factory() as db:
            result = await preview(db)
            assert len(result.groups) == 20
            assert all(len(group.issues) == 1 for group in result.groups)
            assert len(statements) < 30
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)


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


async def test_apply_only_selected_missing_facts_with_provider_and_inheritance(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, metron, _ = await seed(db)
        sid, link = series.id, metron.id
        iid = await db.scalar(select(Issue.id))
    async with factory.begin() as db:
        plan = await preview(db)
        kind, edition = f"series:{sid}:publication_type", f"series:{sid}:edition_types"
        assert set(plan.ready_codes) == {kind, edition}
        token = publication_apply.confirmation(plan, 1)
        assert await publication_apply.apply(db, 1, token, [edition]) == 1
    async with factory.begin() as db:
        series = await db.get(Series, sid)
        saved = await db.scalar(select(PublicationClassification))
        assert saved.series_identity_id == link and saved.identity_revision == 1
        assert saved.source == "metron_api" and saved.external_id == "21"
        assert saved.edition_types == ["omnibus"] and saved.publication_type is None
        from pullbox.models.metadata_baseline import MetadataChange

        journal = await db.scalar(
            select(MetadataChange).filter_by(workflow="reconcile", series_id=sid)
        )
        assert journal.decisions == [
            {
                "field": "edition_types",
                "decision": "filled",
                "reason": "classification",
                "new_source": "metron_api",
            }
        ]
        child = await classification(db, series, iid)
        assert child.edition_types == ("omnibus",) and not child.publication_type
        assert child.inherited == ("edition_types",)
        assert child.sources["edition_types"] == "metron_api"
        assert (await import_publications(db, {iid}))[iid] == {
            "metron_api_series": {"edition_types": ["omnibus"]}
        }
        assert (await db.get(Issue, iid)).issue_type == IssueType.TPB
        assert not (await db.scalars(select(IssueEdition))).all()
        with pytest.raises(ValueError):
            await publication_apply.apply(db, 1, token, [kind])
        plan = await preview(db)
        assert plan.ready_codes == (kind,)
        assert (
            await publication_apply.apply(db, 1, publication_apply.confirmation(plan, 1), [kind])
            == 1
        )
        assert not (await preview(db)).ready_codes
        facts = await classification(db, series, iid)
        assert facts.publication_type == "collected_edition" and facts.edition_types == ("omnibus",)


async def test_refresh_preserves_only_accepted_series_facts_until_replaced(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, _, _ = await seed(db)
        sid, iid = series.id, await db.scalar(select(Issue.id))
        plan = await preview(db)
        await publication_apply.apply(
            db, 1, publication_apply.confirmation(plan, 1), [f"series:{sid}:edition_types"]
        )
    partial = ProviderSeriesRead(
        source=MetadataSource.METRON_API,
        identity_namespace=Namespace.METRON,
        external_id="21",
        title="A Collection",
        year_start=2020,
        publication_choices={"binding": "Hardcover"},
    )
    for label, expected in [
        (None, ["omnibus"]),
        ("Omnibus", ["omnibus"]),
        (None, ["omnibus"]),
        ("Deluxe", ["deluxe"]),
        (None, []),
    ]:
        async with factory.begin() as db:
            await record_series(db, sid, [partial.model_copy(update={"series_type": label})])
        async with factory() as db:
            row = await db.scalar(select(PublicationClassification))
            assert row.edition_types == expected
            assert row.binding == "hardcover"
            if not label:
                assert row.publication_type is None  # Never approved the inferred type.
            child = await classification(db, await db.get(Series, sid), iid)
            assert child.edition_types == tuple(expected)
            imported = (await import_publications(db, {iid}))[iid]["metron_api_series"]
            assert imported.get("edition_types", []) == expected


async def test_reject_wrong_operator_stale_and_forged_publications(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, _, _ = await seed(db)
        sid = series.id
        iid = await db.scalar(select(Issue.id))
    async with factory.begin() as db:
        plan = await preview(db, query="Collection")
        token = publication_apply.confirmation(plan, 1)
        code = f"series:{sid}:publication_type"
        for operator, proof, selected, query, page in [
            (2, token, [code], "Collection", 1),
            (1, token + "x", [code], "Collection", 1),
            (1, token, [code], "", 1),
            (1, token, [code], "Collection", 2),
            (1, token, [], "Collection", 1),
            (1, token, [code, code], "Collection", 1),
            (1, token, [code, f"issue:{iid}:binding"], "Collection", 1),
        ]:
            with pytest.raises(ValueError):
                await publication_apply.apply(db, operator, proof, selected, query=query, page=page)
        series = await db.get(Series, sid)
        series.year_start = 2021
        await db.flush()
        with pytest.raises(ValueError):
            await publication_apply.apply(db, 1, token, [code], query="Collection")
        assert not (await db.scalars(select(PublicationClassification))).all()


async def test_expiry_and_identity_change_during_submission_are_rejected(
    identity_probe_db, monkeypatch
):
    from itsdangerous import TimestampSigner

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await seed(db)
    async with factory.begin() as db:
        plan = await preview(db)
        with monkeypatch.context() as clock:
            clock.setattr(TimestampSigner, "get_timestamp", lambda self: 100)
            expired = publication_apply.confirmation(plan, 1)
        with pytest.raises(ValueError, match="expired"):
            await publication_apply.apply(db, 1, expired, list(plan.ready_codes))

        async def relink_after_preview(session, **kwargs):
            current = await preview(session, **kwargs)
            observation = await session.scalar(select(SeriesProviderObservation))
            link = await session.get(SeriesExternalIdentity, observation.identity_id)
            link.revision += 1
            # Even identical labels don't authorize a write against a replacement link.
            observation.values_json = {**observation.values_json, "revision": link.revision}
            await session.flush()
            return current

        monkeypatch.setattr(publication_apply.review, "preview", relink_after_preview)
        with pytest.raises(ValueError, match="changed while saving"):
            await publication_apply.apply(
                db, 1, publication_apply.confirmation(plan, 1), list(plan.ready_codes)
            )
        assert not (await db.scalars(select(PublicationClassification))).all()


async def test_partial_issue_apply_preserves_raw_labels_and_skips_binding(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, _, locg = await seed(db)
        child = await db.scalar(select(IssueExternalIdentity))
        binding = Binding(child.id, child.revision, locg.id, locg.revision)
        sid, iid = series.id, child.issue_id
        db.add(
            PublicationClassification(
                issue_identity_id=child.id,
                source="locg",
                identity_revision=child.revision,
                external_id="33",
                raw_labels={"construction": "Sewn"},
                construction="sewn",
                edition_types=[],
            )
        )
    book = EditionDetail(
        id=33,
        parent_id=32,
        local_number="1",
        title="A Collection Vol. 1 TP",
        slug="a-collection-vol-1-tp",
    )
    await LocgStore(factory).save_detail(32, book, IssueDetails(), datetime.now(UTC), binding)
    async with factory.begin() as db:
        plan = await preview(db)
        assert plan.groups[0].issues[0].status == "Partially verified"
        code = f"issue:{iid}:volume_designation"
        assert code in plan.ready_codes and f"issue:{iid}:binding" not in plan.ready_codes
        assert (
            await publication_apply.apply(db, 1, publication_apply.confirmation(plan, 1), [code])
            == 1
        )
    async with factory.begin() as db:
        saved = (await db.scalars(select(PublicationClassification))).one()
        assert saved.volume_number == 1 and saved.volume_designation == "volume"
        assert saved.raw_labels["construction"] == "Sewn" and not saved.binding
        result = await classification(db, await db.get(Series, sid), iid)
        assert result.construction == "sewn" and result.volume_number == 1
        assert result.sources["volume_designation"] == "locg"
        assert (await preview(db)).groups[0].issues[0].status == "Needs review"
        assert not (await db.get(Series, sid)).binding
    async with factory.begin() as db:
        link = await db.scalar(select(IssueExternalIdentity))
        await record_locg_issue(db, link, None, IssueDetails(cover_type="Perfect Bound"))
        saved = await db.scalar(select(PublicationClassification))
        assert (saved.volume_designation, saved.volume_number) == ("volume", 1)
        assert saved.construction == "perfect_bound" and not saved.binding
        # A new ordinal must replace both parts, even if only the number changes.
        await record_locg_issue(
            db,
            link,
            Publication(id=33, title="A Collection Vol. 2 TP"),
            IssueDetails(cover_type="Perfect Bound"),
        )
        await db.refresh(saved)
        assert (saved.volume_designation, saved.volume_number) == ("volume", 2)
        assert "reconciled" not in saved.raw_labels


async def test_rollback_entire_publication_selection_on_write_failure(
    identity_probe_db, monkeypatch
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await seed(db)
    async with factory.begin() as db:
        plan = await preview(db)
        publish = publication_apply._publish

        async def fail_after_write(*args, **kwargs):
            await publish(*args, **kwargs)
            await db.flush()
            raise ValueError("write interrupted")

        monkeypatch.setattr(publication_apply, "_publish", fail_after_write)
        with pytest.raises(ValueError, match="write interrupted"):
            await publication_apply.apply(
                db, 1, publication_apply.confirmation(plan, 1), list(plan.ready_codes)
            )
        assert not (await db.scalars(select(PublicationClassification))).all()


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
        report = await preview(db)
        (group,) = report.groups
        issue = group.issues[0]
        fields = {f.label: f for f in issue.fields}
        assert fields["Numbering"].evidence == ("LOCG: Volume 1",)
        assert fields["Binding"].proposed == "Trade Paperback"
        assert "printing" in fields["Binding"].reason
        assert issue.status == "Partially verified"
        assert issue.verified_fields == (fields["Numbering"],)
        assert report.counts["Partially verified"] == 1
        assert report.verified_field_count == len(group.series.verified_fields) + 1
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


def test_unchanged_legacy_and_identity_warnings_are_information_not_edits():
    fields = _compare(
        PublicationRead(binding="hardcover"),
        "tpb",
        [Evidence(MetadataSource.GCD_LOCAL, PublicationFacts(binding="hardcover"))],
        set(),
        printing=False,
        reviewed=True,
    )
    record = Record(1, "An Omnibus", "TPB", fields)
    assert record.status == "Information only"
    assert not record.verified_fields
    assert "legacy" in fields[0].note and "identity only" in fields[0].note
    assert not fields[0].reason


def test_empty_consensus_and_saved_provider_conflict_stay_in_review():
    fields = _compare(
        PublicationRead(binding="hardcover", conflicts=("binding",)),
        "standard",
        [
            Evidence("locg", PublicationFacts(volume_designation="volume", volume_number=1)),
            Evidence(
                MetadataSource.COMICVINE_LOCAL,
                PublicationFacts(volume_designation="book", volume_number=1),
            ),
        ],
        set(),
        printing=True,
        reviewed=False,
    )
    binding, number = fields
    assert binding.current == binding.proposed == "Hardcover"
    assert not number.current and not number.proposed
    assert all("disagree" in field.reason for field in fields)
    record = Record(1, "Book One", "Standard", fields)
    assert record.status == "Needs review"
    assert not record.verified_fields


def test_withheld_series_default_remains_visible_for_review_without_an_issue_offer():
    fields = _compare(
        PublicationRead(conflicts=("binding",)), "issue", [], set(), printing=True, reviewed=False
    )
    (binding,) = fields
    assert not binding.current and not binding.proposed and not binding.verified
    assert "disagree" in binding.reason


def test_only_independent_verified_fields_can_be_inherited():
    facts = PublicationFacts(
        publication_type="graphic_novel",
        binding="hardcover",
        volume_designation="volume",
        volume_number=1,
    )
    offers = [Evidence("locg", facts)]
    fields = _compare(
        PublicationRead(), "standard", offers, {"binding"}, printing=True, reviewed=False
    )
    parent = Record(1, "Novel", "Standard", fields)
    assert parent.status == "Partially verified"
    assert [f.label for f in parent.verified_fields] == ["Publication type", "Numbering"]
    child = _compare(
        PublicationRead(), "standard", offers, set(), printing=True, reviewed=False, parent=parent
    )
    assert [f.label for f in child if f.via_series] == ["Publication type"]
    assert [f.label for f in Record(2, "Novel #1", "Issue", child).verified_fields] == [
        "Binding",
        "Numbering",
    ]
    blocked = Record(1, "Novel", "Standard", fields, "Verified provider links differ.")
    assert blocked.status == "Needs review"
    assert not blocked.verified_fields
    separate = _compare(
        PublicationRead(), "standard", offers, set(), printing=True, reviewed=False, parent=blocked
    )
    assert not any(f.via_series for f in separate)


@pytest.fixture
def catalog(monkeypatch):
    volume = ProviderSeriesRead(
        source=MetadataSource.GCD_LOCAL,
        identity_namespace=Namespace.GCD,
        external_id="41",
        title="The Hero",
        year_start=2020,
        publishing_format="ongoing series",
    )
    member = ProviderIssueRead(
        source=MetadataSource.GCD_LOCAL,
        identity_namespace=Namespace.GCD,
        series_external_id="41",
        external_id="42",
        issue_number_text="1",
        store_date=date(2020, 11, 4),
        publication_date_choice="January 2021",
        edition_choices=EditionChoices(isbn="9780306406157"),
    )
    source = SimpleNamespace(
        series=AsyncMock(return_value=SimpleNamespace(data=volume)),
        issue=AsyncMock(return_value=SimpleNamespace(data=member)),
        unnumbered_issue_id=AsyncMock(return_value="42"),
    )

    async def open_catalog(db, policies):
        return Catalogs(policies, [], source, False)

    monkeypatch.setattr(Catalogs, "open", open_catalog)
    return volume, member, source


async def linked_series(db):
    series = Series(title="The Hero", sort_title="Hero", year_start=2020, issue_count=1)
    db.add(series)
    await db.flush()
    issue = Issue(
        series_id=series.id,
        issue_number=1,
        store_date=date(2020, 11, 4),
        release_date=date(2021, 1, 1),
    )
    db.add(issue)
    await db.flush()
    db.add_all(
        [
            SeriesExternalIdentity(
                series_id=series.id,
                external_id="41",
                identity_namespace=Namespace.GCD,
                verification_state=State.VERIFIED,
                evidence_kind=IdentityEvidenceKind.USER_SELECTION,
            ),
            IssueExternalIdentity(
                issue_id=issue.id,
                external_id="42",
                identity_namespace=Namespace.GCD,
                verification_state=State.VERIFIED,
                evidence_kind=IdentityEvidenceKind.USER_SELECTION,
            ),
        ]
    )
    await db.flush()
    return series, issue


async def test_refresh_preserves_gcd_facts_only_for_same_source_and_link(
    identity_probe_db, catalog
):
    _, factory, _ = identity_probe_db
    volume, _, _ = catalog
    async with factory.begin() as db:
        series, _ = await linked_series(db)
        sid = series.id
        plan = await preview(db)
        await publication_apply.apply(
            db, 1, publication_apply.confirmation(plan, 1), [f"series:{sid}:publishing_format"]
        )
    local = volume.model_copy(
        update={"publishing_format": None, "publication_choices": {"binding": "Hardcover"}}
    )
    api = local.model_copy(update={"source": MetadataSource.GCD_API_V2})
    async with factory.begin() as db:
        await record_series(db, sid, [api, local])
        rows = {r.source: r for r in await db.scalars(select(PublicationClassification))}
        assert rows[api.source].publishing_format is None
        assert rows[local.source].publishing_format == "ongoing_series"
        assert rows[local.source].binding == "hardcover"
        link = await db.scalar(select(SeriesExternalIdentity))
        link.revision += 1
        await db.flush()
        await record_series(db, sid, [local])
        await db.refresh(rows[local.source])
        assert rows[local.source].publishing_format is None
        assert "reconciled" not in rows[local.source].raw_labels


async def test_refresh_preserves_unrelated_accepted_distribution_on_binding_change(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, _ = await linked_series(db)
        link = SeriesExternalIdentity(
            series_id=series.id,
            external_id="52",
            identity_namespace=Namespace.COMICVINE,
            verification_state=State.VERIFIED,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
        db.add(link)
        await db.flush()
        profile = ProviderSeriesRead(
            source=MetadataSource.COMICVINE_API,
            identity_namespace=Namespace.COMICVINE,
            external_id="52",
            title="The Hero Omnibus",
        )
        await record_series(db, series.id, [profile])
        row = await db.scalar(select(PublicationClassification))
        fill_missing(row, {"binding": "hardcover", "distribution": ("giveaway",)})
        await db.flush()
        await record_series(db, series.id, [profile.model_copy(update={"title": "The Hero TPB"})])
        assert row.binding == "trade_paperback"
        assert not row.edition_types  # The previous label wasn't a reconciled field.
        await record_series(db, series.id, [profile])
        assert row.binding is None
        assert (await classification(db, series)).distribution == ("giveaway",)


async def test_verified_title_variations_keep_edition_words_and_require_unique_run(
    identity_probe_db, catalog
):
    _, factory, _ = identity_probe_db
    volume, _, _ = catalog
    async with factory.begin() as db:
        series, _ = await linked_series(db)
        for title, provider in [
            ("The Hero", "Hero"),
            ("AfterDark", "After Dark"),
            ("Night & Day", "Night and Day"),
            ("War (Collection)", "War [Collection]"),
            ("Hero 2020 Annual", "Hero Annual 2020"),
            ("Hero", "Hero (2020)"),
            ("Hero: The Complete Collection", "Hero Complete Collection"),
            ("Hero - The Complete Collection", "Hero Complete Collection"),
        ]:
            series.title = title
            volume.title = provider
            await db.flush()
            assert (await preview(db)).groups[0].series.status == "Verified", title
        for provider in ["Hero Volume 2", "Hero (2019)", "Hero HC", "Hero Deluxe Edition"]:
            volume.title = provider
            assert (await preview(db)).groups[0].series.status == "Needs review"
        volume.title = "The Hero"
        db.add(Series(title="The Hero", sort_title="Other", year_start=2020))
        await db.flush()
        (first, _) = (await preview(db)).groups
        assert first.series.status == "Needs review"


async def test_article_and_year_difference_reports_the_year(identity_probe_db, catalog):
    _, factory, _ = identity_probe_db
    volume, _, _ = catalog
    volume.title = "Hero"
    volume.year_start = 2019
    async with factory.begin() as db:
        await linked_series(db)
        field = (await preview(db)).groups[0].series.fields[0]
        assert "year" in field.reason and "title" not in field.reason
        assert "2019" in field.reason and "2020" in field.reason


async def singleton(db, catalog, monkeypatch, *, linked):
    volume, member, source = catalog
    series, issue = await linked_series(db)
    owner = Publisher(name="Marvel")
    db.add(owner)
    await db.flush()
    series.publisher_id = owner.id
    series.title = (
        "Final Battle: Opening Shot Sketchbook"
        if linked
        else "Return of Hero - The Complete Collection"
    )
    volume.title = (
        "Final Battle: Opening Shot" if linked else "Hero: Return of Hero - The Complete Collection"
    )
    volume.publisher = "Marvel Comics"
    volume.issue_count = 1
    volume.publishing_format = "one-shot" if linked else "collected edition"
    member.issue_number_text = "[nn]"
    if not linked:
        await db.delete(await db.scalar(select(IssueExternalIdentity)))
    db.add_all(
        [
            SeriesExternalIdentity(
                series_id=series.id,
                external_id="51",
                identity_namespace=Namespace.COMICVINE,
                verification_state=State.VERIFIED,
                evidence_kind=IdentityEvidenceKind.PROVIDER_RESULT,
            ),
            IssueExternalIdentity(
                issue_id=issue.id,
                external_id="52",
                identity_namespace=Namespace.COMICVINE,
                verification_state=State.VERIFIED,
                evidence_kind=IdentityEvidenceKind.PROVIDER_RESULT,
            ),
        ]
    )
    await db.flush()
    identities = [ExternalIdentityRef(Namespace.COMICVINE, MetadataEntityKind.ISSUE, "52")]
    if linked:
        identities.append(ExternalIdentityRef(Namespace.GCD, MetadataEntityKind.ISSUE, "42"))
    saved = MetadataSnapshot(
        entity_kind=MetadataEntityKind.ISSUE,
        identities=tuple(identities),
        values=MetadataValues(issue_number_text="1", store_date=issue.store_date),
    )
    await save_metadata_baselines(db, [MetadataBaselineWrite(issue.id, saved)])
    cv = SimpleNamespace(
        provider_id="51",
        title=series.title if linked else "Return of Hero Complete Collection",
        publisher="Marvel",
        year_start=2020,
        issue_count=1,
    )
    comic = SimpleNamespace(
        provider_id="52",
        series_provider_id="51",
        issue_number=1,
        issue_number_text="1",
        store_date=None if linked else "2020-11-04",
        title="Opening Shot Sketchbook" if linked else "TPB",
    )
    reader = SimpleNamespace(
        series=AsyncMock(return_value=cv), issue_batch=AsyncMock(return_value={"52": comic})
    )
    monkeypatch.setattr("pullbox.services.publication_evidence.get_catalog_reader", lambda: reader)

    async def open_catalog(db, policies):
        return Catalogs(policies, [], source, True)

    monkeypatch.setattr(Catalogs, "open", open_catalog)
    return series, issue, cv, comic


@pytest.mark.parametrize("linked", [True, False])
async def test_verified_singleton_only_supplies_missing_classification(
    identity_probe_db, catalog, monkeypatch, linked
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, issue, _, comic = await singleton(db, catalog, monkeypatch, linked=linked)
        title = series.title
        sid, iid = series.id, issue.id
    async with factory.begin() as db:
        plan = await preview(db)
        parent = plan.groups[0].series
        assert parent.verified_fields and not any(f.reason for f in parent.fields)
        assert any("edition" in e.lower() for f in parent.fields for e in f.evidence)
        code = parent.verified_fields[0].change.code
        token = publication_apply.confirmation(plan, 7)
        comic.series_provider_id = "500"
        with pytest.raises(ValueError):
            await publication_apply.apply(db, 7, token, [code])
        comic.series_provider_id = "51"
        assert await publication_apply.apply(db, 7, token, [code]) == 1
        assert await db.scalar(select(Series.title).where(Series.id == sid)) == title
        assert (
            bool(
                await db.scalar(
                    select(IssueExternalIdentity).where(
                        IssueExternalIdentity.issue_id == iid,
                        IssueExternalIdentity.identity_namespace == Namespace.GCD,
                    )
                )
            )
            == linked
        )


async def test_saved_title_difference_requires_the_same_publisher(
    identity_probe_db, catalog, monkeypatch
):
    _, factory, _ = identity_probe_db
    volume, _, _ = catalog
    async with factory.begin() as db:
        series, _, _, _ = await singleton(db, catalog, monkeypatch, linked=True)
        link = await db.scalar(
            select(SeriesExternalIdentity).where(
                SeriesExternalIdentity.identity_namespace == Namespace.GCD
            )
        )
        record = SeriesProviderObservation(
            identity_id=link.id,
            external_id=link.external_id,
            checked_at=datetime.now(UTC),
            values_json={
                "series_id": series.id,
                "source": MetadataSource.GCD_API_V2.value,
                "revision": link.revision,
                "cross_identities": [],
                "values": {"title": volume.title, "year_start": "2020", "publisher": "Other"},
                "publication": {"publishing_format": "one_shot"},
            },
        )
        db.add(record)
        await db.flush()
        plan = await preview(db)
        assert any("publisher" in f.reason.lower() for f in plan.groups[0].series.fields)
        record.values_json = {
            **record.values_json,
            "values": {**record.values_json["values"], "publisher": "Marvel"},
        }
        await db.flush()
        fields = (await preview(db)).groups[0].series.fields
        assert not any(f.reason for f in fields)
        assert any("GCD API" in source for f in fields for source in f.evidence)


@pytest.mark.parametrize("linked", [True, False])
async def test_singleton_does_not_override_conflicting_evidence(
    identity_probe_db, catalog, monkeypatch, linked
):
    _, factory, _ = identity_probe_db
    volume, member, source = catalog
    async with factory.begin() as db:
        _, _, cv, comic = await singleton(db, catalog, monkeypatch, linked=linked)

        async def check():
            await db.flush()
            return (await preview(db)).groups[0].series.verified_fields

        assert await check()
        for obj, key, value in [
            (volume, "year_start", 2019),
            (volume, "publisher", "Other"),
            (cv, "publisher", "Other"),
            (volume, "title", "Final Battle: Opening Shot HC"),
            (volume, "issue_count", 2),
            (member, "series_external_id", "900"),
            (member, "store_date", date(2020, 11, 5)),
            (member, "gcd_store_date_unverified", True),
            (comic, "series_provider_id", "53"),
            (comic, "store_date", "2021-01-01"),
            (source.unnumbered_issue_id, "return_value", "77"),
        ]:
            before = getattr(obj, key)
            setattr(obj, key, value)
            assert not await check(), key
            setattr(obj, key, before)
        if not linked:
            comic.store_date = None
            assert not await check()
            comic.store_date = "2020-11-04"
        db.add(Series(title=volume.title, sort_title=volume.title, year_start=2020))
        assert not await check()


async def test_cover_year_exception_requires_first_issue_exact_store_and_cover_evidence(
    identity_probe_db, catalog
):
    _, factory, _ = identity_probe_db
    volume, member, _ = catalog
    volume.year_start = 2021
    async with factory.begin() as db:
        _, issue = await linked_series(db)
        assert (await preview(db)).groups[0].series.status == "Verified"
        for key, value in [
            ("store_date", date(2020, 11, 5)),
            ("gcd_store_date_unverified", True),
            ("issue_number_text", "2"),
            ("external_id", "43"),
            ("series_external_id", "51"),
            ("publication_date_choice", "February 2021"),
            ("publication_date_choice", "2021?"),
        ]:
            original = getattr(member, key)
            setattr(member, key, value)
            assert (await preview(db)).groups[0].series.status == "Needs review", key
            setattr(member, key, original)
        issue.release_date = None
        await db.flush()
        assert (await preview(db)).groups[0].series.status == "Needs review"


async def test_unnumbered_issue_requires_singleton_exact_sale_and_same_printing(
    identity_probe_db,
    catalog,
    monkeypatch,
):
    _, factory, _ = identity_probe_db
    volume, member, source = catalog
    volume.title = "A Collection"
    member.issue_number_text = "[nn]"
    async with factory.begin() as db:
        series, _, _ = await seed(db)
        series.issue_count = 1
        issue = await db.scalar(select(Issue))
        issue.store_date = member.store_date
        db.add_all(
            [
                SeriesExternalIdentity(
                    series_id=series.id,
                    external_id="41",
                    identity_namespace=Namespace.GCD,
                    verification_state=State.VERIFIED,
                    evidence_kind=IdentityEvidenceKind.USER_SELECTION,
                ),
                IssueExternalIdentity(
                    issue_id=issue.id,
                    external_id="42",
                    identity_namespace=Namespace.GCD,
                    verification_state=State.VERIFIED,
                    evidence_kind=IdentityEvidenceKind.USER_SELECTION,
                ),
            ]
        )
        await db.flush()
        snapshot = MetadataSnapshot(
            entity_kind=MetadataEntityKind.ISSUE,
            identities=tuple(
                ExternalIdentityRef(ns, MetadataEntityKind.ISSUE, key)
                for ns, key in [(Namespace.LOCG, "33"), (Namespace.GCD, "42")]
            ),
            values=MetadataValues(issue_number_text="1", store_date=issue.store_date),
        )
        await save_metadata_baselines(db, [MetadataBaselineWrite(issue.id, snapshot)])

        async def status():
            await db.flush()
            return (await preview(db)).groups[0].issues[0].status

        assert await status() == "Verified"
        source.unnumbered_issue_id.assert_awaited_with(
            "41",
            2020,
            store_date=date(2020, 11, 4),
            automatic=True,
        )
        source.unnumbered_issue_id.return_value = "99"
        assert await status() == "Needs review"
        source.unnumbered_issue_id.return_value = "42"
        member.store_date = date(2020, 11, 5)
        assert await status() == "Needs review"
        member.store_date = issue.store_date
        member.edition_choices = EditionChoices(isbn="9780140328721")
        assert await status() == "Needs review"
        member.edition_choices = EditionChoices(isbn="9780306406157")
        with monkeypatch.context() as patch:
            patch.setattr("pullbox.services.publication_evidence.reviewed_edition", lambda *_: True)
            assert await status() == "Needs review"
        db.add(Issue(series_id=series.id, issue_number=2))
        assert await status() == "Needs review"


async def test_matching_saved_identifier_can_prove_construction_without_a_format_change(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await seed(db)
        observation = await db.scalar(select(IssueProviderObservation))
        observation.values_json = {
            **observation.values_json,
            "detail": {
                **observation.values_json["detail"],
                "cover_type": "Perfect Bound",
            },
        }
        issue = await db.scalar(select(Issue))
        db.add(
            IssueEdition(issue_id=issue.id, edition_key="library", edition_format="Trade Paperback")
        )
        snapshot = MetadataSnapshot(
            entity_kind=MetadataEntityKind.ISSUE,
            identities=(ExternalIdentityRef(Namespace.LOCG, MetadataEntityKind.ISSUE, "33"),),
            values=MetadataValues(edition_format="Trade Paperback", isbn="9780306406157"),
        )
        await db.flush()
        await save_metadata_baselines(db, [MetadataBaselineWrite(issue.id, snapshot)])
        plan = await preview(db)
        child = plan.groups[0].issues[0]
        assert child.status == "Verified"
        assert [f.proposed for f in child.fields if f.proposed != f.current] == ["Perfect Bound"]
        await publication_apply.apply(
            db, 1, publication_apply.confirmation(plan, 1), [f"issue:{issue.id}:construction"]
        )
        link = await db.scalar(select(IssueExternalIdentity))
        await record_locg_issue(db, link, None, IssueDetails(edition_format="Trade Paperback"))
        saved = await db.scalar(select(PublicationClassification))
        assert saved.construction == "perfect_bound" and saved.binding == "trade_paperback"


async def test_cover_construction_is_not_missing_or_a_binding(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, _ = await linked_series(db)
        issue = await db.scalar(select(Issue))
        series.binding = "Hardcover; perfect bound"
        db.add(IssueEdition(issue_id=issue.id, edition_key="library", cover_type="Case Bound"))
        await db.flush()
        (group,) = (await preview(db)).groups
        (child,) = group.issues
        assert {f.label: f.current for f in child.fields} == {
            "Binding": "Hardcover",
            "Construction": "Case Bound",
        }
        assert child.status == "Already current"


async def test_matching_issue_proposal_depends_on_verified_parent_not_numbering(
    identity_probe_db, catalog
):
    _, factory, _ = identity_probe_db
    volume, _, _ = catalog
    volume.publishing_format = "graphic novel"
    async with factory.begin() as db:
        series, _, _ = await seed(db)
        series.title = volume.title
        await db.delete(await db.scalar(select(SeriesProviderObservation)))
        row = await db.scalar(select(IssueProviderObservation))
        row.values_json = {**row.values_json, "detail": {"edition_format": "Graphic Novel"}}
        db.add(
            SeriesExternalIdentity(
                series_id=series.id,
                external_id="41",
                identity_namespace=Namespace.GCD,
                verification_state=State.VERIFIED,
                evidence_kind=IdentityEvidenceKind.USER_SELECTION,
            )
        )
        await db.flush()
        report = await preview(db)
        assert report.counts["Verified"] == 1
        child = report.groups[0].issues[0]
        assert child.status == "Via series"
        assert not child.fields[0].current and child.fields[0].via_series
        assert "LOCG: Graphic Novel" in child.fields[0].evidence
        volume.year_start = 2019
        report = await preview(db)
        assert report.groups[0].series.status == "Needs review"
        assert report.groups[0].issues[0].status == "Verified"
