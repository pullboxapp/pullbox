"""Series defaults must never become issue metadata or cross publishers."""

from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.models import Imprint, Issue, Publisher, Series
from pullbox.schemas.series_metadata_editor import SeriesMetadataEditorReview
from pullbox.services.issue_library_editor import save_issue_library
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
from pullbox.services.series_metadata_editor import prepare_series_editor
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import edit as edit_file
from tests.integration.metadata_identity.test_series_editor_contract import save
from tests.integration.metadata_identity.test_series_sidecar import (
    managed_series as _managed_series,
)

managed_series = _managed_series


@pytest.fixture
async def imprint_series(managed_series):
    factory, sid, _, _, _ = managed_series
    async with factory.begin() as db:
        publisher = Publisher(name="DC")
        db.add(publisher)
        await db.flush()
        imprint = Imprint(publisher_id=publisher.id, name="Vertigo Comics")
        db.add(imprint)
        await db.flush()
        series = await db.get(Series, sid)
        series.publisher_id, series.imprint_id = publisher.id, imprint.id
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        return factory, sid, iid, imprint.id


async def set_imprint(factory, sid, name):
    await save(
        factory,
        sid,
        SeriesMetadataEditorReview.model_validate(
            {
                "mode": "library_only",
                "edits": {
                    "imprint": {"action": "set", "value": name, "protect_from_refresh": False}
                },
            }
        ),
    )


async def test_series_editor_uses_standard_name_without_renaming_shared_row(imprint_series):
    factory, sid, _, original_id = imprint_series
    async with factory() as db:
        editor = await prepare_series_editor(db, sid, SeriesMetadataEditorReview())
        field = next(f for f in editor.preview.editor_fields if f.key == "series.imprint")
        assert field.current == field.proposed == "Vertigo"
    await set_imprint(factory, sid, "DC Comics - Vertigo")
    async with factory() as db:
        state = await read_series_refresh_state(db, sid)
        assert state.series.values.imprint == state.series.baseline.values.imprint == "Vertigo"
        assert (await db.get(Series, sid)).imprint_id == original_id
        assert (await db.scalars(select(Imprint.name))).all() == ["Vertigo Comics"]
        editor = await prepare_series_editor(db, sid, SeriesMetadataEditorReview())
        field = next(f for f in editor.preview.editor_fields if f.key == "series.imprint")
        assert not field.overridden


async def test_series_default_is_dynamic_not_a_saved_issue_value(imprint_series, managed_series):
    factory, sid, iid, _ = imprint_series
    _, _, _, folder, comic = managed_series
    before = comic.read_bytes()
    current = await read(factory, iid)
    assert current.inherited_values["imprint"] == "Vertigo"
    assert current.values["imprint"] == ""
    assert current.source_labels["imprint"] == "Series"
    async with factory.begin() as db:
        await save_issue_library(
            db, iid, review(current, title=dict(source="custom", value="One", protect=False))
        )
    await set_imprint(factory, sid, "Black Label")
    changed = await read(factory, iid)
    assert changed.inherited_values["imprint"] == "DC Black Label"
    async with factory() as db:
        state = await read_series_refresh_state(db, sid)
        assert state.issues[0].baseline.values.imprint is None
        assert (await db.get(Issue, iid)).imprint_id is None
    assert comic.read_bytes() == before and not (folder / "series.json").exists()


async def test_lock_captures_standardized_imprint_without_following_later_changes(imprint_series):
    factory, sid, iid, _ = imprint_series
    form = await read(factory, iid)
    async with factory.begin() as db:
        await save_issue_library(
            db,
            iid,
            review(
                form,
                imprint=dict(source="custom", value="Vertigo", protect=True, pin_inherited=True),
            ),
        )
    await set_imprint(factory, sid, "Black Label")
    saved = await read(factory, iid)
    assert saved.values["imprint"] == "Vertigo"
    assert saved.source_labels["imprint"] == "Series"
    assert "imprint" in saved.protected_fields
    assert "imprint" not in saved.inherited_values


async def test_explicit_match_and_protected_blank_both_override_inheritance(imprint_series):
    factory, sid, iid, original_id = imprint_series
    async with factory.begin() as db:
        sibling = Issue(series_id=sid, issue_number=2)
        db.add(sibling)
        await db.flush()
        other = sibling.id
    for issue, edit in (
        (iid, dict(source="custom", value="Vertigo", protect=False)),
        (other, dict(source="clear", protect=True)),
    ):
        current = await read(factory, issue)
        async with factory.begin() as db:
            await save_issue_library(db, issue, review(current, imprint=edit))
        assert "imprint" not in (await read(factory, issue)).inherited_values
    await set_imprint(factory, sid, "Another line")
    explicit, blank = await read(factory, iid), await read(factory, other)
    assert explicit.values["imprint"] == "Vertigo"
    assert "imprint" not in explicit.inherited_values
    assert "imprint" in blank.protected_fields and not blank.values["imprint"]
    assert "imprint" not in blank.inherited_values
    async with factory.begin() as db:
        assert (await db.get(Issue, iid)).imprint_id == original_id
        unlocked = await save_issue_library(
            db, other, review(blank, imprint=dict(source="reset", protect=False))
        )
        assert unlocked.inherited_values["imprint"] == "Another line"
        assert (await db.get(Issue, other)).imprint_id is None


async def test_inherited_imprint_does_not_become_an_embedded_claim(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        state = plan.target.binding.metadata
        iid = state.issues[0].local_id
        async with factory.begin() as db:
            publisher = Publisher(name="Dark Horse Comics")
            db.add(publisher)
            await db.flush()
            imprint = Imprint(publisher_id=publisher.id, name="Curious Objects")
            db.add(imprint)
            await db.flush()
            series = await db.get(Series, state.series.local_id)
            series.publisher_id, series.imprint_id = publisher.id, imprint.id
        await edit_file(factory, iid, {"title": {"source": "custom", "value": "New title"}})
        with ZipFile(path) as archive:
            assert ET.fromstring(archive.read("ComicInfo.xml")).find("Imprint") is None
            assert ET.fromstring(archive.read("MetronInfo.xml")).find("Publisher/Imprint") is None
        current = await read(factory, iid)
        assert not current.values["imprint"]
        assert current.inherited_values["imprint"] == "Curious Objects"


async def test_mismatched_parent_cannot_supply_an_imprint(imprint_series):
    factory, sid, iid, _ = imprint_series
    async with factory.begin() as db:
        other = Publisher(name="Independent Press")
        db.add(other)
        await db.flush()
        (await db.get(Series, sid)).publisher_id = other.id
    assert "imprint" not in (await read(factory, iid)).inherited_values
