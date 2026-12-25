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


@pytest.mark.parametrize(
    ("series_type", "issue_type", "expected"),
    [
        (SeriesType.STANDARD, IssueType.ISSUE, "regular"),
        (SeriesType.ANNUAL, IssueType.ANNUAL, "annual"),
        (SeriesType.ANNUAL, IssueType.ISSUE, "annual"),
        (SeriesType.SPECIAL, IssueType.ISSUE, "special"),
        (SeriesType.STANDARD, IssueType.SPECIAL, "special"),
        (SeriesType.VOLUME, IssueType.ISSUE, ""),
        (SeriesType.TPB, IssueType.ISSUE, ""),
        (SeriesType.ONE_SHOT, IssueType.ISSUE, ""),
        (SeriesType.STANDARD, IssueType.TPB, ""),
    ],
)
async def test_designation_maps_tracking_without_reclassifying_books(
    managed_series, series_type, issue_type, expected
):
    factory, sid, _, _, _ = managed_series
    async with factory.begin() as db:
        (await db.get(Series, sid)).series_type = series_type
        issue = await db.scalar(select(Issue).where(Issue.series_id == sid))
        issue.issue_type = issue_type
        iid = issue.id
    async with factory() as db:
        form = await read_issue_library(db, iid)
        assert form.values["issue_designation"] == expected
        assert form.source_labels["issue_designation"] == (
            "Derived from library classification" if expected else "None"
        )
        if series_type == SeriesType.STANDARD and issue_type == IssueType.ISSUE:
            assert (
                form.source_labels["publication_type"]
                == "Series (derived from library classification)"
            )
        assert form.publication_options["issue_designation"] == {
            "regular": "Regular",
            "annual": "Annual",
            "special": "Special",
        }


async def test_designation_is_an_issue_only_override_including_protected_blanks(managed_series):
    factory, sid, _, _, comic = managed_series
    before = comic.read_bytes()
    assert "issue_designation" not in await fields(factory, sid)
    async with factory() as db:
        issue = await db.scalar(select(Issue).where(Issue.series_id == sid))
        iid, original = issue.id, (issue.issue_type, issue.issue_number)
    for edit, expected in [
        ({"source": "custom", "value": "annual", "protect": True}, "annual"),
        ({"source": "clear", "protect": True}, ""),
    ]:
        async with factory.begin() as db:
            form = await read_issue_library(db, iid)
            await save_issue_library(
                db,
                iid,
                IssueMetadataEditorReview.model_validate(
                    {
                        "library_revision": form.revision,
                        "edits": {"issue_designation": edit},
                    }
                ),
            )
        async with factory() as db:
            result = await read_issue_library(db, iid)
            assert result.values["issue_designation"] == expected
            assert result.source_labels["issue_designation"] == ("Custom" if expected else "None")
            assert "issue_designation" in result.protected_fields
            issue = await db.get(Issue, iid)
            assert (issue.issue_type, issue.issue_number) == original
    assert comic.read_bytes() == before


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
        assert form.inherited_values["cover_color"] == "Full Color"
        assert form.inherited_values["interior_color"] == "Black and White"
        assert form.inherited_codes["cover_color"] == "full_color"
        assert form.inherited_codes["interior_color"] == "black_and_white"
        assert not {"cover_color", "interior_color"} & form.publication_notes.keys()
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
        assert "interior_color" not in saved.inherited_values
        assert "interior_color" in saved.protected_fields
        assert "cover_color" in saved.inherited_values
        assert (await db.get(Series, sid)).color == "Color Cover; Black and White Interior"
    assert comic.read_bytes() == before


async def test_physical_defaults_are_live_until_pinned_and_rechecked_on_save(managed_series):
    from tests.integration.metadata_identity.test_issue_content_rating import review

    factory, sid, _, _, comic = managed_series
    before = comic.read_bytes()
    expected = {
        "cover_color": "full_color",
        "interior_color": "black_and_white",
        "cover_type": "Glossy",
        "paper_stock": "Matte",
        "dimensions": "6.88 x 10.44 in",
    }
    async with factory.begin() as db:
        series = await db.get(Series, sid)
        series.color = "Color Cover; Black and White Interior"
        series.paper_stock = "glossy cover; matte paper interiors"
        series.dimensions = '6.88" x 10.44"'
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert all(not form.values[k] and form.source_labels[k] == "Series" for k in expected)
        assert {
            k: form.inherited_codes.get(k, form.inherited_values[k]) for k in expected
        } == expected
        pins = review(
            form,
            **{
                k: {"source": "custom", "value": v, "protect": True, "pin_inherited": True}
                for k, v in expected.items()
            },
        )
        (await db.get(Series, sid)).dimensions = "Digest"
    with pytest.raises(ValueError, match="changed"):
        async with factory.begin() as db:
            await save_issue_library(db, iid, pins)
    async with factory.begin() as db:
        assert (await read_issue_library(db, iid)).inherited_values["dimensions"] == "Digest"
        (await db.get(Series, sid)).dimensions = '6.88" x 10.44"'
    async with factory.begin() as db:
        await save_issue_library(db, iid, pins)
    async with factory.begin() as db:
        series = await db.get(Series, sid)
        series.color, series.paper_stock, series.dimensions = "color", "Bond", "Digest"
    async with factory.begin() as db:
        saved = await read_issue_library(db, iid)
        assert {k: saved.values[k] for k in expected} == expected
        assert all(saved.source_labels[k] == "Series" for k in expected)
        assert expected.keys() <= set(saved.protected_fields)
        assert not saved.inherited_values.keys() & expected.keys()
        cleared = await save_issue_library(
            db, iid, review(saved, **{k: {"source": "clear", "protect": True} for k in expected})
        )
        assert all(not cleared.values[k] for k in expected)
        assert not cleared.inherited_values.keys() & expected.keys()
    assert comic.read_bytes() == before


async def test_legacy_issue_color_flag_takes_precedence_over_series_color(managed_series):
    from pullbox.core.comicinfo_text import ColorFlag

    factory, sid, *_ = managed_series
    async with factory.begin() as db:
        (await db.get(Series, sid)).color = "Color Cover; Color Interior"
        issue = await db.scalar(select(Issue).where(Issue.series_id == sid))
        iid = issue.id
        issue.black_and_white = ColorFlag.YES
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.values["interior_color"] == "black_and_white"
        assert "interior_color" not in form.inherited_values
        assert form.inherited_codes["cover_color"] == "full_color"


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
            "issue_designation",
            "publication_edition",
            "publication_frequency",
            "publication_binding",
            "construction",
            "cover_color",
            "interior_color",
            "cover_type",
            "paper_stock",
            "dimensions",
            "distribution",
            "volume_designation",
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
        await record_locg_issue(db, link, Publication(id=702, title="Legacy Omnibus Vol. 3 HC"))
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.values["publication_edition"] == "omnibus"
        assert form.values["volume_number"] == "3"
        assert form.values["volume_designation"] == "volume"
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
                            "volume_number",
                            "volume_designation",
                        )
                    },
                }
            ),
        )
        for key in (
            "publication_type",
            "publication_binding",
            "publication_edition",
            "volume_number",
            "volume_designation",
        ):
            assert result.values[key] == form.values[key]
            assert result.source_labels[key] == "LOCG"
            assert key in result.protected_fields

        restored = await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": result.revision,
                    "edits": {"publication_binding": {"source": "clear", "protect": False}},
                }
            ),
        )
        assert restored.values["publication_binding"] == "hardcover"
        assert restored.source_labels["publication_binding"] == "LOCG"
        assert "publication_binding" not in restored.protected_fields
        relocked = await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": restored.revision,
                    "edits": {"publication_binding": {"source": "library", "protect": True}},
                }
            ),
        )
        assert "publication_binding" in relocked.protected_fields
        assert relocked.values["publication_binding"] == "hardcover"
        assert relocked.source_labels["publication_binding"] == "LOCG"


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
        assert form.inherited_values["dimensions"] == "Standard US"
        assert form.inherited_values["paper_stock"] == "Glossy"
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
        assert "paper_stock" not in form.inherited_values
        assert form.values["paper_stock"] == ""
        other = await read_issue_library(db, sibling_id)
        assert other.values["dimensions"] == other.values["paper_stock"] == ""
        assert other.inherited_values["dimensions"] == "Standard US"
        parent = await db.get(Series, sid)
        assert (parent.dimensions, parent.paper_stock) == ("Standard US", "Glossy")
    assert comic.read_bytes() == before


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("standard Modern Age U.S.", "Standard Modern Age US"),
        ('6 5/8" x 10 3/16"', "6 5/8 x 10 3/16 in"),
        ("7.25 in. x 10.875 in.", "7.25 x 10.875 in"),
    ],
)
async def test_issue_dimensions_standardize_without_assigning_series_evidence(
    managed_series, raw, expected
):
    factory, sid, _, _, comic = managed_series
    before = comic.read_bytes()
    async with factory.begin() as db:
        parent = await db.get(Series, sid)
        parent.dimensions = raw
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.values["dimensions"] == ""
        assert form.inherited_values["dimensions"] == expected
        assert expected in form.publication_options["dimensions"]
        assert "Digest" in form.publication_options["dimensions"]
        await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {"dimensions": {"source": "custom", "value": raw, "protect": True}},
                }
            ),
        )
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.values["dimensions"] == expected
        assert "dimensions" in form.protected_fields
        assert "dimensions" not in form.inherited_values
        assert (await db.get(Series, sid)).dimensions == raw
        cleared = await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {"dimensions": {"source": "clear", "protect": True}},
                }
            ),
        )
        assert not cleared.values["dimensions"]
        assert "dimensions" not in cleared.inherited_values
    assert comic.read_bytes() == before


async def test_legacy_size_survives_unrelated_edits_and_mixed_series_is_not_a_preset(
    managed_series, monkeypatch
):
    from pullbox.services import issue_metadata_editor

    factory, sid, _, _, _ = managed_series
    original = "Oblong album with fold-out"
    async with factory.begin() as db:
        parent = await db.get(Series, sid)
        parent.dimensions = "Digest (#1-2); magazine size (#3)"
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        form = await read_issue_library(db, iid)
        assert "dimensions" not in form.inherited_values
        assert parent.dimensions not in form.publication_options["dimensions"]
        # Simulate the old free-text editor.
        with monkeypatch.context() as patch:
            patch.setattr(issue_metadata_editor, "custom_issue_value", lambda field, value: value)
            await save_issue_library(
                db,
                iid,
                IssueMetadataEditorReview.model_validate(
                    {
                        "library_revision": form.revision,
                        "edits": {
                            "dimensions": {"source": "custom", "value": original, "protect": True}
                        },
                    }
                ),
            )
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.values["dimensions"] == original
        saved = await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {
                        "paper_stock": {"source": "custom", "value": "Glossy", "protect": False}
                    },
                }
            ),
        )
        assert saved.values["dimensions"] == original
        assert "dimensions" in saved.protected_fields


async def test_cover_and_interior_defaults_are_independent_issue_choices(managed_series):
    factory, sid, _, _, comic = managed_series
    before = comic.read_bytes()
    raw = "glossy cover; matte paper interiors"
    async with factory.begin() as db:
        parent = await db.get(Series, sid)
        parent.paper_stock = raw
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.inherited_values["cover_type"] == "Glossy"
        assert form.inherited_values["paper_stock"] == "Matte"
        assert form.values["cover_type"] == form.values["paper_stock"] == ""
        await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {
                        "cover_type": {
                            "source": "custom",
                            "value": "Card Stock Cover",
                            "protect": True,
                        },
                        "paper_stock": {
                            "source": "custom",
                            "value": "BOND paper",
                            "protect": False,
                        },
                    },
                }
            ),
        )
    async with factory() as db:
        form = await read_issue_library(db, iid)
        assert form.values["cover_type"] == "Cardstock"
        assert form.values["paper_stock"] == "Bond"
        assert "cover_type" in form.protected_fields
        assert "paper_stock" not in form.protected_fields
        assert not {"paper_stock", "cover_type"} & form.inherited_values.keys()
        assert (await db.get(Series, sid)).paper_stock == raw
    assert comic.read_bytes() == before


async def test_distribution_default_and_volume_scope(managed_series):
    factory, sid, _, folder, comic = managed_series
    before = comic.read_bytes()
    rows = await fields(factory, sid)
    assert rows["volume"].label == "Series volume"
    assert rows["volume_count"].label == "Total volumes"
    assert "volume_number" not in rows and "volume_designation" not in rows
    assert {opt.value for opt in rows["distribution"].options} == {
        "print",
        "digital_only",
        "promotional",
        "giveaway",
    }
    plan = await save(
        factory,
        sid,
        request(
            volume={"action": "set", "value": "02"},
            volume_count={"action": "set", "value": 4},
            distribution={"action": "set", "value": "print"},
        ),
    )
    async with factory() as db:
        assert (await run_series_editor_target(db, plan, 0))["outcome"] == "saved"
    async with factory.begin() as db:
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        sibling = Issue(series_id=sid, issue_number=2)
        db.add(sibling)
        await db.flush()
        sibling_id = sibling.id
    saved_sidecar = (folder / "series.json").read_bytes()
    assert json.loads(saved_sidecar)["pullbox"]["snapshot"]["values"]["distribution"] == "print"
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.inherited_values["distribution"] == "Print"
        assert (
            form.values["distribution"]
            == form.values["volume_number"]
            == form.values["volume_designation"]
            == ""
        )
        assert "volume_number" not in form.inherited_values
        await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {
                        key: {"source": "custom", "value": value, "protect": True}
                        for key, value in (
                            ("volume_designation", "book"),
                            ("volume_number", "3"),
                            ("distribution", "giveaway"),
                        )
                    },
                }
            ),
        )
    await save(factory, sid, request(distribution={"action": "set", "value": "digital_only"}))
    async with factory.begin() as db:
        parent = await db.get(Series, sid)
        assert (parent.volume, parent.volume_count) == ("02", 4)
        own = await classification(db, parent, iid)
        other = await classification(db, parent, sibling_id)
        assert (own.volume_designation, own.volume_number, own.distribution) == (
            "book",
            3,
            ("giveaway",),
        )
        assert (other.volume_designation, other.volume_number, other.distribution) == (
            None,
            None,
            ("digital_only",),
        )
        form = await read_issue_library(db, iid)
        assert {"volume_designation", "volume_number", "distribution"} <= set(form.protected_fields)
        assert form.values["volume_number"] == "3"
        assert form.values["manga_volume"] == ""
        cleared = await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {
                        key: {"source": "clear", "protect": True}
                        for key in ("distribution", "volume_number", "volume_designation")
                    },
                }
            ),
        )
        assert "distribution" not in cleared.inherited_values
        assert not cleared.values["volume_number"] and not cleared.values["volume_designation"]
        reset = await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": cleared.revision,
                    "edits": {"distribution": {"source": "reset", "protect": False}},
                }
            ),
        )
        assert reset.inherited_values["distribution"] == "Digital Only"
    assert (folder / "series.json").read_bytes() == saved_sidecar
    assert comic.read_bytes() == before


async def test_book_number_cannot_borrow_a_missing_designation(managed_series):
    factory, sid, _, _, _ = managed_series
    async with factory.begin() as db:
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        initial = await read_issue_library(db, iid)
        with pytest.raises(ValueError, match=r"(?i)volume designation"):
            await save_issue_library(
                db,
                iid,
                IssueMetadataEditorReview.model_validate(
                    {
                        "library_revision": initial.revision,
                        "edits": {
                            "volume_number": {"source": "custom", "value": "3", "protect": False},
                            "volume_designation": {"source": "library", "protect": False},
                        },
                    }
                ),
            )
        assert (await read_issue_library(db, iid)).revision == initial.revision


@pytest.mark.parametrize(
    "designation,number",
    [
        ("part", None),
        (None, "1"),
        ("book", "0"),
        ("volume", "2.5"),
        ("chapter", "3"),
        ("volume", "-1"),
        ("volume", "1000000"),
    ],
)
async def test_invalid_book_numbers_are_never_saved(managed_series, designation, number):
    factory, sid, _, _, _ = managed_series
    async with factory.begin() as db:
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        initial = await read_issue_library(db, iid)
        with pytest.raises(ValueError, match=r"(?i)volume|designation|publication detail"):
            await save_issue_library(
                db,
                iid,
                IssueMetadataEditorReview.model_validate(
                    {
                        "library_revision": initial.revision,
                        "edits": {
                            key: {"source": "custom", "value": value, "protect": False}
                            for key, value in (
                                ("volume_designation", designation),
                                ("volume_number", number),
                            )
                            if value is not None
                        },
                    }
                ),
            )
        assert (await read_issue_library(db, iid)).revision == initial.revision


async def test_inherited_binding_uses_standard_code_and_locks_only_the_displayed_value(
    managed_series,
):
    from tests.integration.metadata_identity.test_issue_content_rating import review

    factory, sid, _, _, comic = managed_series
    before = comic.read_bytes()
    async with factory.begin() as db:
        (await db.get(Series, sid)).binding = "squarebound; trade paperback"
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.inherited_codes["publication_binding"] == "trade_paperback"
        assert form.inherited_codes["construction"] == "squarebound"
        assert form.source_labels["publication_binding"] == "Series"
        assert not form.values["publication_binding"]
        lock = review(
            form,
            publication_binding={
                "source": "custom",
                "value": "trade_paperback",
                "pin_inherited": True,
                "protect": True,
            },
        )
        (await db.get(Series, sid)).binding = "hardcover"
    with pytest.raises(ValueError, match="changed"):
        async with factory.begin() as db:
            await save_issue_library(db, iid, lock)
    async with factory.begin() as db:
        (await db.get(Series, sid)).binding = "squarebound; trade paperback"
    async with factory.begin() as db:
        saved = await save_issue_library(db, iid, lock)
        assert saved.values["publication_binding"] == "trade_paperback"
        assert saved.source_labels["publication_binding"] == "Series"
        assert "publication_binding" in saved.protected_fields
        assert saved.inherited_codes["construction"] == "squarebound"
    async with factory.begin() as db:
        (await db.get(Series, sid)).binding = "hardcover"
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.values["publication_binding"] == "trade_paperback"
        restored = await save_issue_library(
            db, iid, review(form, publication_binding={"source": "clear", "protect": False})
        )
        assert restored.inherited_codes["publication_binding"] == "hardcover"
        assert not restored.values["publication_binding"]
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
