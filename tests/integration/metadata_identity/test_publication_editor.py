"""The two editors share publication facts, not ownership or file type."""

import json

import pytest
from sqlalchemy import select

from pullbox.models import Issue, Series
from pullbox.models.issue import IssueType
from pullbox.models.series import SeriesType
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
from pullbox.schemas.series_metadata_editor import SeriesMetadataEditorReview
from pullbox.services.archive_series_metadata import archive_render_series
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.services.publication_classification import classification
from pullbox.services.series_metadata_editor import prepare_series_editor, run_series_editor_target
from tests.integration.metadata_identity.test_series_editor_contract import save
from tests.integration.metadata_identity.test_series_sidecar import managed_series as _managed

managed_series = _managed


async def fields(factory, sid):
    async with factory() as db:
        plan = await prepare_series_editor(db, sid, SeriesMetadataEditorReview())
        return {f.key[7:]: f for f in plan.preview.editor_fields if f.editable}


def request(**edits):
    return SeriesMetadataEditorReview.model_validate({"edits": edits})


async def test_series_color_is_evidence_not_an_issue_edit(managed_series):
    factory, sid, _, _, comic = managed_series
    before = comic.read_bytes()
    async with factory.begin() as db:
        series = await db.get(Series, sid)
        series.color = "Color Cover; Black and White Interior"
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
    assert "color" not in await fields(factory, sid)
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.publication_notes["cover_color"] == "Series suggests: Full Color."
        assert form.publication_notes["interior_color"] == "Series suggests: Black and White."
        assert form.values["cover_color"] == form.values["interior_color"] == ""
        saved = await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {"interior_color": {"source": "clear", "protect": True}},
                }
            ),
        )
        assert "interior_color" not in saved.publication_notes
        assert "interior_color" in saved.protected_fields
        assert "cover_color" in saved.publication_notes
        assert (await db.get(Series, sid)).color == "Color Cover; Black and White Interior"
    assert comic.read_bytes() == before


async def test_editor_can_override_physical_details_without_changing_tracking_types(managed_series):
    factory, sid, _, _, comic = managed_series
    before = comic.read_bytes()
    async with factory.begin() as db:
        series = await db.get(Series, sid)
        series.series_type = SeriesType.OMNIBUS
        issue = await db.scalar(select(Issue).where(Issue.series_id == sid))
        iid = issue.id
        issue.issue_type = IssueType.HC
    rows = await fields(factory, sid)
    assert not {"publication_type", "publication_edition", "publication_binding"} & rows.keys()
    async with factory() as db:
        facts = await classification(db, await db.get(Series, sid), editor=True)
        assert facts.publication_type == "collected_edition"
        assert facts.edition_types == ("omnibus",)
        assert not facts.binding
    await save(
        factory,
        sid,
        request(
            publication_type={"action": "set", "value": "anthology"},
            publication_edition={"action": "set", "value": "deluxe"},
            publishing_format={"action": "set", "value": "one_shot"},
        ),
    )
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.inherited_values["publication_type"] == "Anthology"
        assert "publishing_format" not in form.inherited_values
        assert (
            await classification(db, await db.get(Series, sid), iid)
        ).publishing_format == "one_shot"
        assert form.inherited_values["publication_edition"] == "Deluxe"
        assert form.values["publication_binding"] == "hardcover"
        assert set(form.publication_options) == {
            "publication_type",
            "publication_edition",
            "publication_binding",
            "construction",
            "cover_color",
            "interior_color",
        }
        result = await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {
                        "publication_binding": {"source": "library", "protect": True},
                        "publication_edition": {
                            "source": "custom",
                            "value": "anniversary",
                            "protect": False,
                        },
                    },
                }
            ),
        )
        assert "publication_binding" in result.protected_fields
        assert result.values["publication_edition"] == "anniversary"
    async with factory() as db:
        assert (await db.get(Series, sid)).series_type == SeriesType.OMNIBUS
        assert (await db.get(Issue, iid)).issue_type == IssueType.HC
        assert (await read_issue_library(db, iid)).values["publication_binding"] == "hardcover"
    assert comic.read_bytes() == before


async def test_lock_uses_verified_issue_observation_even_without_a_raw_edition(managed_series):
    from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.models.metadata_identity import IssueExternalIdentity
    from pullbox.providers.metadata.locg import Publication
    from pullbox.services.publication_classification import record_locg_issue

    factory, sid, _, _, _ = managed_series
    async with factory.begin() as db:
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        link = IssueExternalIdentity(
            issue_id=iid,
            identity_namespace=IdentityNamespace.LOCG,
            external_id="702",
            verification_state=IdentityVerificationState.VERIFIED,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
        db.add(link)
        await db.flush()
        await record_locg_issue(db, link, Publication(id=702, title="Legacy Omnibus HC"))
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.values["publication_edition"] == "omnibus"
        result = await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {
                        key: {"source": "library", "protect": True}
                        for key in (
                            "publication_type",
                            "publication_binding",
                            "publication_edition",
                        )
                    },
                }
            ),
        )
        for key in ("publication_type", "publication_binding", "publication_edition"):
            assert result.values[key] == form.values[key]
            assert result.source_labels[key] == "LOCG"
            assert key in result.protected_fields


async def test_publication_controls_split_existing_evidence_and_preserve_xml(managed_series):
    factory, sid, _, folder, comic = managed_series
    before = comic.read_bytes()
    async with factory.begin() as db:
        (await db.get(Series, sid)).binding = "squarebound; trade paperback"
    await save(factory, sid, request(archive_format={"action": "set", "value": "Limited Series"}))
    rows = await fields(factory, sid)
    assert (
        not {
            "publication_binding",
            "construction",
            "publication_type",
            "publication_edition",
            "dimensions",
            "paper_stock",
        }
        & rows.keys()
    )
    assert not {"archive_format", "binding", "series_type"} & rows.keys()
    async with factory() as db:
        facts = await classification(db, await db.get(Series, sid))
        assert facts.binding == "trade_paperback"
        assert facts.construction == "squarebound"
    assert rows["publishing_format"].current == "limited_series"
    assert rows["publishing_format"].overridden
    plan = await save(
        factory, sid, request(publication_binding={"action": "set", "value": "hardcover"})
    )
    async with factory() as db:
        assert (await run_series_editor_target(db, plan, 0))["outcome"] == "saved"
        facts = await classification(db, await db.get(Series, sid))
        assert (facts.binding, facts.construction, facts.publishing_format) == (
            "hardcover",
            "squarebound",
            "limited_series",
        )
    assert archive_render_series(plan.snapshot).values.series_type == "Limited Series"
    assert (
        json.loads((folder / "series.json").read_text())["pullbox"]["snapshot"]["values"][
            "publication_binding"
        ]
        == "hardcover"
    )
    plan = await save(
        factory,
        sid,
        request(
            publishing_format={
                "action": "set",
                "value": "ongoing_series",
                "protect_from_refresh": False,
            }
        ),
    )
    assert archive_render_series(plan.snapshot).values.series_type == "standard"
    assert (await fields(factory, sid))["publishing_format"].current == "ongoing_series"
    assert comic.read_bytes() == before


async def test_digital_chapter_is_not_a_run_length_or_an_ownership_choice(managed_series):
    factory, sid, _, _, _ = managed_series
    await save(factory, sid, request(archive_format={"action": "set", "value": "Digital Chapter"}))
    rows = await fields(factory, sid)
    assert rows["publishing_format"].current == ""
    plan = await save(
        factory, sid, request(publishing_format={"action": "set", "value": "limited_series"})
    )
    assert archive_render_series(plan.snapshot).values.series_type == "Digital Chapter"
    assert plan.snapshot.values.series_type == "standard"
    with pytest.raises(ValueError):
        await save(factory, sid, request(construction={"action": "set", "value": "Hardcover"}))


async def test_issue_dimensions_and_stock_do_not_change_the_run_or_another_copy(managed_series):
    factory, sid, _, _, comic = managed_series
    before = comic.read_bytes()
    async with factory.begin() as db:
        parent = await db.get(Series, sid)
        parent.dimensions = "Standard US"
        parent.paper_stock = "Glossy"
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        sibling = Issue(series_id=sid, issue_number=2)
        db.add(sibling)
        await db.flush()
        sibling_id = sibling.id
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.publication_notes["dimensions"] == "Series suggests: Standard US."
        assert form.publication_notes["paper_stock"] == "Series suggests: Glossy."
        assert not form.values["dimensions"] and not form.values["paper_stock"]
        await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {
                        "dimensions": {"source": "custom", "value": "6 x 9 in", "protect": True},
                        "paper_stock": {"source": "clear", "protect": True},
                    },
                }
            ),
        )
    async with factory() as db:
        form = await read_issue_library(db, iid)
        assert form.values["dimensions"] == "6 x 9 in"
        assert {"paper_stock", "dimensions"} <= set(form.protected_fields)
        assert "paper_stock" not in form.publication_notes
        assert form.values["paper_stock"] == ""
        other = await read_issue_library(db, sibling_id)
        assert other.values["dimensions"] == other.values["paper_stock"] == ""
        assert other.publication_notes["dimensions"] == "Series suggests: Standard US."
        parent = await db.get(Series, sid)
        assert (parent.dimensions, parent.paper_stock) == ("Standard US", "Glossy")
    assert comic.read_bytes() == before


async def test_issue_binding_and_construction_override_only_the_selected_issue(managed_series):
    factory, sid, _, _, comic = managed_series
    original = comic.read_bytes()
    async with factory.begin() as db:
        (await db.get(Series, sid)).binding = "squarebound; trade paperback"
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        other = Issue(series_id=sid, issue_number=2)
        db.add(other)
        await db.flush()
        sibling = other.id
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert "publication_binding" in form.values and "construction" in form.values
        assert form.inherited_values["publication_binding"] == "Trade Paperback"
        updated = await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {
                        "publication_binding": {
                            "source": "custom",
                            "value": "hardcover",
                            "protect": True,
                        },
                        "construction": {"source": "clear", "protect": True},
                    },
                }
            ),
        )
        assert updated.values["publication_binding"] == "hardcover"
        assert "construction" not in updated.inherited_values
    async with factory() as db:
        parent = await db.get(Series, sid)
        selected = await classification(db, parent, iid)
        untouched = await classification(db, parent, sibling)
        assert (selected.binding, selected.construction) == ("hardcover", None)
        assert (untouched.binding, untouched.construction) == ("trade_paperback", "squarebound")
    assert comic.read_bytes() == original
