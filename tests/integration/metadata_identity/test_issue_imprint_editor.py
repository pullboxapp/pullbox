"""An issue imprint is not a new publisher, a series edit, or a reusable resource ID."""

from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from pullbox.models import Issue, Publisher, Series
from pullbox.services.archive_metadata_preservation import ArchiveMetadataRenderError
from pullbox.services.issue_file_metadata import file_metadata_error
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import edit
from tests.integration.metadata_identity.test_issue_tag_editor import preview, source


@pytest.mark.parametrize("legacy", [True, False])
async def test_issue_imprint_alias_retains_selected_value_and_legacy_record(
    identity_probe_db, tmp_path, legacy
):
    from sqlalchemy import select

    from pullbox.models import Imprint
    from pullbox.services.issue_library_editor import save_issue_library
    from pullbox.services.metadata_series_refresh_state import read_series_refresh_state

    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (_, _, plan):
        binding = plan.target.binding.metadata
        issue_id = binding.issues[0].local_id
        series_id = binding.series.local_id
        async with factory.begin() as db:
            publisher = Publisher(name="DC Comics")
            db.add(publisher)
            await db.flush()
            (await db.get(Series, series_id)).publisher_id = publisher.id
            if legacy:
                db.add(Imprint(publisher_id=publisher.id, name="Vertigo Comics"))
        current = await read(factory, issue_id)
        async with factory.begin() as db:
            await save_issue_library(
                db,
                issue_id,
                review(
                    current, imprint=dict(source="custom", value="Vertigo Comics", protect=False)
                ),
            )
        async with factory() as db:
            state = await read_series_refresh_state(db, series_id)
            member = state.issues[0]
            assert member.values.imprint == member.baseline.values.imprint == "Vertigo"
            assert (await db.scalars(select(Imprint.name))).all() == [
                "Vertigo Comics" if legacy else "Vertigo"
            ]


async def test_imprint_frequency_library_save_clear_and_file_safety(identity_probe_db, tmp_path):
    from sqlalchemy import text

    from pullbox.services.issue_library_editor import save_issue_library

    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        binding = plan.target.binding.metadata
        issue_id = binding.issues[0].local_id
        current = await read(factory, issue_id)
        original = path.read_bytes(), path.stat().st_mtime_ns
        imprint = dict(source="custom", value="Night Line", protect=True)
        with pytest.raises(ValueError, match="publisher"):
            async with factory.begin() as session:
                await save_issue_library(session, issue_id, review(current, imprint=imprint))
        async with factory.begin() as session:
            publisher = Publisher(name="Example Press")
            session.add(publisher)
            await session.flush()
            series = await session.get(Series, binding.series.local_id)
            series.publisher_id = publisher.id
            series.publication_frequency = "Legacy series schedule"
            sibling = Issue(series_id=series.id, issue_number=51)
            session.add(sibling)
            await session.flush()
            sibling_id = sibling.id
        for key in (issue_id, sibling_id):
            current = await read(factory, key)
            assert not current.values["publication_frequency"]
            assert "publication_frequency" not in current.inherited_values
            assert "Every other month" in current.publication_options["publication_frequency"]
            async with factory.begin() as session:
                await save_issue_library(
                    session,
                    key,
                    review(
                        current,
                        imprint=imprint,
                        publication_frequency=dict(
                            source="custom", value="Every 2 months", protect=False
                        ),
                    ),
                )
        stored = await read(factory, issue_id)
        assert (
            stored.values["imprint"] == "Night Line"
            and stored.values["publication_frequency"] == "Every other month"
        )
        assert (
            "imprint" in stored.protected_fields
            and "publication_frequency" not in stored.protected_fields
        )
        async with factory.begin() as session:
            issue = await session.get(Issue, issue_id)
            sibling = await session.get(Issue, sibling_id)
            assert issue.imprint_id and issue.imprint_id == sibling.imprint_id
            assert issue.publication_frequency == "Every other month"
            assert (
                await session.scalar(text("SELECT count(*) FROM imprints WHERE name='Night Line'"))
                == 1
            )
            await save_issue_library(
                session,
                issue_id,
                review(
                    stored,
                    imprint=dict(source="clear", protect=True),
                    publication_frequency=dict(source="clear", protect=True),
                ),
            )
        cleared = await read(factory, issue_id)
        assert not cleared.values["publication_frequency"]
        assert "publication_frequency" in cleared.protected_fields
        assert "publication_frequency" not in cleared.inherited_values
        async with factory() as session:
            series = await session.get(Series, binding.series.local_id)
            assert series.publication_frequency == "Legacy series schedule"
            assert (
                await session.get(Issue, sibling_id)
            ).publication_frequency == "Every other month"
        assert (await read(factory, sibling_id)).values["imprint"] == "Night Line"
        assert (await read(factory, issue_id)).values["imprint"] == ""
        assert (path.read_bytes(), path.stat().st_mtime_ns) == original


def test_imprint_frequency_choices_are_explicit_issue_details_only():
    from pullbox.providers.metadata import gcd_api_normalization, metron_normalization
    from pullbox.services.issue_editor_sources import _values

    row = {
        "id": 123,
        "number": "1",
        "series": {"id": 456, "imprint": {"id": 6, "name": "Series"}},
        "publisher": {"name": "Press"},
    }
    assert "imprint" not in _values(metron_normalization.issue_detail(row))
    exact = {**row, "imprint": {"id": 7, "name": "Night Line"}}
    assert _values(metron_normalization.issue_detail(exact))["imprint"] == "Night Line"
    assert "imprint" not in _values(metron_normalization.issue(exact))
    gcd = {**row, "indicia_frequency": "monthly"}
    assert _values(gcd_api_normalization.issue_detail(gcd))["publication_frequency"] == "Monthly"
    assert "publication_frequency" not in _values(gcd_api_normalization.issue(gcd))


async def test_issue_imprint_keeps_publisher_and_does_not_transfer_imprint_id(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        binding = plan.target.binding.metadata
        issue = binding.issues[0].local_id
        async with factory.begin() as session:
            publisher = Publisher(name="Example Press")
            session.add(publisher)
            await session.flush()
            publisher_id = publisher.id
            series = await session.get(Series, binding.series.local_id)
            series.publisher_id = publisher_id
            sibling = Issue(series_id=series.id, issue_number=51, title="Sibling")
            session.add(sibling)
            await session.flush()
            sibling_id = sibling.id

        async def replace(ci, mi):
            await source(
                factory,
                plan,
                path,
                "",
                "",
                ci_extra=f"<Publisher>Example Press</Publisher><Imprint>{ci}</Imprint>",
                mi_extra='<Publisher id="8"><Name>Example Press</Name>'
                f'<Imprint id="9">{mi}</Imprint></Publisher>',
            )

        def check(label, imprint_id):
            with ZipFile(path) as archive:
                ci = ET.fromstring(archive.read("ComicInfo.xml"))
                mi = ET.fromstring(archive.read("MetronInfo.xml"))
                assert ci.findtext("Publisher") == mi.findtext("Publisher/Name") == "Example Press"
                assert mi.find("Publisher").attrib == {"id": "8"}
                assert ci.findtext("Imprint") == mi.findtext("Publisher/Imprint") == label
                node = mi.find("Publisher/Imprint")
                assert (node.get("id") if node is not None else None) == imprint_id
                assert archive.read("page.jpg") == b"page bytes"

        await replace("Old", "Legacy")
        before = path.read_bytes()
        initial = await preview(factory, issue)
        field = next(f for f in initial.editor_fields if f.label == "Imprint")
        assert field.editable and not initial.ready
        assert {o.source: o.value for o in field.options if o.value} == {
            "ComicInfo.xml": "Old",
            "MetronInfo.xml": "Legacy",
        }
        keep = {"imprint": {"source": "MetronInfo.xml"}}
        assert (await preview(factory, issue, keep)).ready and path.read_bytes() == before
        await edit(factory, issue, keep)
        check("Legacy", "9")
        assert (await read(factory, issue)).source_labels["imprint"] == "MetronInfo.xml"
        async with factory() as session:
            assert (await session.get(Issue, issue)).imprint_id is not None
        await edit(factory, issue, {"imprint": {"source": "custom", "value": "New Line"}})
        check("New Line", None)
        stored = next(
            f for f in (await preview(factory, issue)).editor_fields if f.key == "issue.imprint"
        )
        assert stored.current == "New Line" and stored.overridden and not stored.differs
        await replace("External", "External")
        before = path.read_bytes()
        drift = await preview(factory, issue, {"title": {"source": "custom", "value": "Unrelated"}})
        assert not drift.ready and any(c.key == "xml.Imprint" for c in drift.conflicts)
        assert path.read_bytes() == before
        await edit(factory, issue, {"imprint": {"source": "clear"}})
        check(None, None)
        async with factory() as session:
            assert (await session.get(Issue, issue)).imprint_id is None
        signature = path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns
        assert await edit(factory, issue, {"imprint": {"source": "reset"}}) == "override_released"
        assert (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) == signature
        async with factory() as session:
            assert (await session.get(Series, binding.series.local_id)).publisher_id == publisher_id
            assert (await session.get(Issue, sibling_id)).title == "Sibling"


async def test_issue_without_publisher_can_clear_or_return_to_series_not_invent_parent(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(factory, plan, path, "", "", ci_extra="<Imprint>Legacy</Imprint>")
        before = path.read_bytes()
        report = await preview(factory, issue)
        assert not report.ready
        note = next(c.note for c in report.conflicts if c.key == "xml.Imprint")
        assert "publisher" in note and "clear" in note.lower()
        field = next(f for f in report.editor_fields if f.key == "issue.imprint")
        assert field.differs and "publisher" in field.reason and "Clear value" in field.reason
        with pytest.raises(ArchiveMetadataRenderError) as error:
            await preview(factory, issue, {"imprint": {"source": "custom", "value": "Another"}})
        assert "publisher" in file_metadata_error(error.value)
        assert path.read_bytes() == before
        await edit(factory, issue, {"imprint": {"source": "clear"}})
        with ZipFile(path) as archive:
            for member in ("ComicInfo.xml", "MetronInfo.xml"):
                root = ET.fromstring(archive.read(member))
                assert root.find("Publisher") is None and root.find(".//Imprint") is None
