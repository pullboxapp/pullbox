"""Naming uses saved identities and honors independent physical copies."""

from datetime import UTC, datetime
from pathlib import Path

from pullbox.core.import_file_edition import FilePublication
from pullbox.core.library_naming import compute_target_filename
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.models.issue import Issue, IssueType
from pullbox.models.issue_edition import IssueEdition, IssueEditionIdentifier
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.models.publisher import Imprint, Publisher
from pullbox.models.series import Series, SeriesType
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import MetadataDomain
from pullbox.services.naming_context import for_copy, issue_contexts


async def test_naming_inheritance_and_library_edition_not_other_printings(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory() as db:
        publisher = Publisher(name="Test Press")
        db.add(publisher)
        await db.flush()
        imprint = Imprint(publisher_id=publisher.id, name="Dark")
        db.add(imprint)
        await db.flush()
        series = Series(
            title="Example",
            sort_title="Example",
            publisher=publisher,
            imprint_id=imprint.id,
            series_type=SeriesType.OMNIBUS,
        )
        a, b = [Issue(series=series, issue_type=IssueType.OMNIBUS, issue_number=n) for n in (1, 2)]
        db.add_all([a, b])
        await db.flush()
        for key, code in (("library", "9780000000002"), ("alternate", "9780000000019")):
            ed = IssueEdition(issue_id=a.id, edition_key=key, printing="2")
            db.add(ed)
            await db.flush()
            db.add(
                IssueEditionIdentifier(
                    issue_edition_id=ed.id, scheme="isbn", literal=code, normalized=code
                )
            )
        snapshot = MetadataSnapshot(
            entity_kind=MetadataEntityKind.ISSUE,
            identities=(),
            values=MetadataValues(),
            origins=(
                FieldOrigin(
                    field="imprint",
                    domain=MetadataDomain.CORE,
                    observed_at=datetime.now(UTC),
                    user_override=True,
                ),
            ),
        )
        db.add(
            IssueMetadataBaseline(
                issue_id=b.id, revision=1, snapshot_json=snapshot.model_dump_json()
            )
        )
        await db.flush()
        template = (
            "{Series} {Imprint} {Binding:long} {EditionType} {VolumeNumber:02d} {Printing} {ISBN}"
        )
        data = await issue_contexts(db, [(a, series), (b, series)], template)
        assert data[b.id].fields.get("Imprint", "") == ""
        for binding, expected in (
            ("hardcover", "Hardcover"),
            ("trade_paperback", "Trade Paperback"),
        ):
            physical = FilePublication(
                issue_id=a.id,
                reviewed=True,
                issue_type=IssueType.OMNIBUS,
                binding=binding,
                volume_designation="book",
                volume_number=3,
            )
            kind, context = for_copy(a, data[a.id], physical)
            assert (
                compute_target_filename(
                    a,
                    series,
                    Path("file.cbr"),
                    {"non_standard_file_template": template},
                    issue_type_override=kind,
                    metadata=context,
                    publication=physical,
                )
                == f"Example Dark {expected} Omnibus 03 2 9780000000002.cbr"
            )
        assert data[a.id].facts.binding is None
        assert not db.dirty
