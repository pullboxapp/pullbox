"""Persisted series edits keep their scope across both supported databases."""

import json
from datetime import UTC, datetime

import pytest

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models import Series
from pullbox.schemas.series_metadata_editor import SeriesMetadataEditorReview
from pullbox.services import language_reconciliation
from pullbox.services.metadata_assembly import assemble_metadata
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
from pullbox.services.series_metadata_editor import (
    prepare_series_editor,
    run_series_editor_target,
    save_series_editor,
)
from tests.integration.metadata_identity.test_series_sidecar import (
    managed_series as _managed_series,
)
from tests.unit.test_metadata_discovery import row, runtime

managed_series = _managed_series


async def save(factory, series_id, review):
    async with factory() as session:
        prepared = await prepare_series_editor(session, series_id, review)
    async with factory() as session:
        plan = await save_series_editor(session, series_id, review, prepared.preview.review_key)
        await session.commit()
    return plan


@pytest.mark.parametrize(
    ("public_fields", "expected"),
    [
        ({"name": "Verified multi-provider series"}, ["Verified multi-provider series"]),
        ({"name": "Public name", "title": "Old title", "series": "Alias"}, ["Public name"]),
        ({"Title": "Legacy title", "series": "Legacy series"}, ["Legacy title"]),
        ({"metadata": {"Series": "Legacy series"}}, ["Legacy series"]),
        ({"name": "", "title": "Old title"}, []),
        ({}, []),
    ],
)
async def test_one_public_sidecar_title_per_file(managed_series, public_fields, expected):
    factory, series_id, _, folder, _ = managed_series
    review = SeriesMetadataEditorReview()
    async with factory() as session:
        base = await prepare_series_editor(session, series_id, review)
    sidecar = folder / "series.json"
    sidecar.write_text(
        json.dumps(
            {
                "comicid": 42,
                "pullbox": {"schema_version": 1, "snapshot": base.snapshot.model_dump(mode="json")},
                **public_fields,
            }
        )
    )
    before = sidecar.read_bytes()
    async with factory() as session:
        editor = await prepare_series_editor(session, series_id, review)
    field = next(f for f in editor.preview.editor_fields if f.key == "series.title")
    assert [s.value for s in field.sources if s.token != "library"] == expected
    assert sidecar.read_bytes() == before


async def test_one_choice_per_series_file_for_each_editor_field(managed_series):
    factory, series_id, _, folder, _ = managed_series
    review = SeriesMetadataEditorReview()
    async with factory() as session:
        base = await prepare_series_editor(session, series_id, review)
    snapshot = base.snapshot.model_dump(mode="json")
    snapshot["values"].update(
        publisher="Earlier publisher",
        language="en",
        year_end=2025,
        publication_titles=[{"name": "Le Port", "language": "fr"}],
    )
    sidecar = folder / "series.json"
    sidecar.write_text(
        json.dumps(
            {
                "comicid": 42,
                "name": "Public title",
                "sort_title": "Public sorting title",
                "Publisher": "Earlier publisher",
                "metadata": {"publisher": "Current publisher", "Country": "UK"},
                "Genres": ["Fantasy", "Noir"],
                "Keywords": ["New York, NY", "Dark"],
                "year": 2020,
                "year_start": 2000,
                "year_end": None,
                "status": "ended",
                "series_status": "unknown",
                "booktype": "Print",
                "type": "annual",
                "summary": "Legacy description",
                "volume": "1",
                "VolumeCount": 4,
                "archive_format": "Limited Series",
                "publication_titles": "Unrelated user key",
                "pullbox": {"schema_version": 1, "snapshot": snapshot},
            }
        )
    )
    before = sidecar.read_bytes()
    async with factory() as session:
        editor = await prepare_series_editor(session, series_id, review)
    choices = {
        f.key.removeprefix("series."): [s.value for s in f.sources if s.token != "library"]
        for f in editor.preview.editor_fields
        if f.editable
    }
    assert choices == {
        "title": ["Public title"],
        "sort_title": ["Public sorting title"],
        "publisher": ["Current publisher"],
        "imprint": [],
        "genres": ["Fantasy\nNoir"],
        "keywords": ["New York, NY\nDark"],
        "country": ["GB"],
        "publication_notes": [],
        "year_start": ["2020"],
        "year_end": [],
        "description": ["Legacy description"],
        "status": ["ended"],
        "language": ["en"],
        "volume": ["1"],
        "volume_count": ["4"],
        "distribution": [],
        "publishing_format": ["limited_series"],
        "publication_titles": ["Le Port (fr)"],
    }
    assert sidecar.read_bytes() == before


async def test_hidden_year_certainty_follows_the_original_year_only(managed_series):
    factory, sid, _, folder, _ = managed_series

    async def edit(**edits):
        plan = await save(factory, sid, SeriesMetadataEditorReview.model_validate({"edits": edits}))
        async with factory() as session:
            assert (await run_series_editor_target(session, plan, 0))["outcome"] == "saved"
        return plan.snapshot.values

    await edit(
        year_start=dict(action="set", value=1985, protect_from_refresh=False),
        year_end=dict(action="set", value=1996, protect_from_refresh=False),
        year_start_uncertain=dict(action="set", value="Exact", protect_from_refresh=False),
        year_end_uncertain=dict(action="set", value="Approximate", protect_from_refresh=False),
    )
    saved = await edit(publication_notes=dict(action="set", value="Unrelated"))
    assert saved.year_start_uncertain is False and saved.year_end_uncertain is True
    changed = await edit(year_start=dict(action="set", value=1986))
    assert changed.year_start_uncertain is None and changed.year_end_uncertain is True
    cleared = await edit(year_end=dict(action="clear"))
    assert cleared.year_end is None and cleared.year_end_uncertain is None
    metadata = json.loads((folder / "series.json").read_text())
    for key in ("year_start_uncertain", "year_end_uncertain"):
        assert metadata[key] is None
        assert metadata["pullbox"]["snapshot"]["values"].get(key) is None


async def test_historical_country_can_be_protected_but_not_assigned_as_new(managed_series):
    factory, sid, _, folder, _ = managed_series
    async with factory.begin() as db:
        series = await db.get(Series, sid)
        series.country = "YU"
    async with factory() as db:
        editor = await prepare_series_editor(
            db, sid, SeriesMetadataEditorReview(mode="library_only")
        )
    field = next(f for f in editor.preview.editor_fields if f.key == "series.country")
    assert field.current == field.proposed == "YU"
    assert all(o.value != "YU" for o in field.options)
    await save(
        factory,
        sid,
        SeriesMetadataEditorReview.model_validate(
            {"mode": "library_only", "edits": {"country": {"action": "library"}}}
        ),
    )
    async with factory() as db:
        saved = (await read_series_refresh_state(db, sid)).series
        assert saved.values.country == "YU"
        assert any(o.field == "country" and o.user_override for o in saved.baseline.origins)
    assert not (folder / "series.json").exists()


async def test_locking_legacy_keywords_keeps_the_saved_spelling(managed_series):
    from pullbox.services.metadata_assembly import supplement
    from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines

    factory, sid, _, folder, _ = managed_series
    async with factory.begin() as db:
        initial = await prepare_series_editor(db, sid, SeriesMetadataEditorReview())
        snapshot = supplement(initial.snapshot, {"keywords": ("monsters",)}, datetime.now(UTC))
        revision = (await read_series_refresh_state(db, sid)).series.baseline_revision
        await save_metadata_baselines(db, [MetadataBaselineWrite(sid, snapshot, revision)])
    await save(
        factory,
        sid,
        SeriesMetadataEditorReview.model_validate(
            {"mode": "library_only", "edits": {"keywords": {"action": "library"}}}
        ),
    )
    async with factory() as db:
        saved = (await read_series_refresh_state(db, sid)).series
        assert saved.values.keywords == ("monsters",)
        assert any(o.field == "keywords" and o.user_override for o in saved.baseline.origins)
    assert not (folder / "series.json").exists()


async def test_series_labels_keep_gcd_provenance_only_for_the_selected_list(managed_series):
    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.schemas.metadata_sources import ComparisonSource, SourceStatus
    from pullbox.services.metadata_editor_origins import sign_comparison

    factory, series_id, _, folder, _ = managed_series
    source = ComparisonSource(
        source=MetadataSource.GCD_LOCAL,
        label="GCD Local",
        status=SourceStatus.OK,
        values={"keywords": "New York, NY\nNoir"},
    )
    async with factory() as session:
        state = await read_series_refresh_state(session, series_id)
    links = tuple(
        (ref.namespace, ref.external_id, revision)
        for ref, verification, revision in state.series.claims
        if verification is IdentityVerificationState.VERIFIED
    )
    sign_comparison(source, MetadataEntityKind.SERIES, series_id, "30", series_links=links)

    def selection(value):
        return SeriesMetadataEditorReview.model_validate(
            {
                "mode": "library_only",
                "edits": {
                    "keywords": {
                        "action": "set",
                        "value": value,
                        "selection": {"source": source.source, "proof": source.proofs["keywords"]},
                    }
                },
            }
        )

    with pytest.raises(ValueError, match="provider links or selected value changed"):
        await save(factory, series_id, selection("Noir"))
    await save(factory, series_id, selection(source.values["keywords"]))
    async with factory() as db:
        editor = await prepare_series_editor(db, series_id, SeriesMetadataEditorReview())
        saved = next(
            field for field in editor.preview.editor_fields if field.key == "series.keywords"
        )
        assert saved.current == source.values["keywords"]
        assert saved.current_source_label == "GCD Local"
    assert not (folder / "series.json").exists()


async def test_series_labels_are_independent_ordered_and_round_trip(managed_series):
    from sqlalchemy import select

    from pullbox.models import IssueLabel, IssueLabelName, SeriesLabel
    from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines

    factory, series_id, _, folder, comic = managed_series
    sidecar = folder / "series.json"
    sidecar.write_text(
        json.dumps(
            {
                "comicid": 42,
                "other": True,
                "metadata": {"Genres": ["Fantasy", "Noir"], "keywords": ["New York, NY"]},
            }
        )
    )
    before = comic.read_bytes()
    async with factory.begin() as db:
        issue = (await read_series_refresh_state(db, series_id)).issues[0]
        snapshot = assemble_metadata(
            MetadataEntityKind.ISSUE,
            issue.identities,
            (),
            (),
            now=datetime.now(UTC),
            current=issue.values.model_copy(update={"genres": ("Noir",)}),
            overrides=frozenset({"genres"}),
        )
        await save_metadata_baselines(db, [MetadataBaselineWrite(issue.local_id, snapshot)])
        await db.flush()
        shared = await db.scalar(select(IssueLabelName.id).where(IssueLabelName.name == "Noir"))
        assert shared is not None
        preview = await prepare_series_editor(db, series_id, SeriesMetadataEditorReview())
        choice = next(f for f in preview.preview.editor_fields if f.key == "series.genres").sources[
            1
        ]
    plan = await save(
        factory,
        series_id,
        SeriesMetadataEditorReview.model_validate(
            {
                "edits": {
                    "genres": {
                        "action": "set",
                        "value": choice.value,
                        "selection": {"source": "series.json", "proof": choice.proof},
                    },
                    "keywords": {
                        "action": "set",
                        "value": "New York, NY\nNoir",
                        "protect_from_refresh": False,
                    },
                }
            }
        ),
    )

    async with factory() as db:
        assert (await run_series_editor_target(db, plan, 0))["outcome"] == "saved"
        state = await read_series_refresh_state(db, series_id)
        assert state.series.values.genres == ("Fantasy", "Noir")
        assert state.series.values.keywords == ("New York, NY", "Noir")
        assert (
            state.issues[0].values.genres == ("Noir",) and state.issues[0].values.keywords is None
        )
        saved = await prepare_series_editor(db, series_id, SeriesMetadataEditorReview())
        fields = {f.key: f for f in saved.preview.editor_fields}
        assert fields["series.genres"].current_source_label == "series.json"
        assert fields["series.genres"].overridden and not fields["series.keywords"].overridden
        assert fields["series.keywords"].current_source_label == "Custom"
        links = (await db.scalars(select(SeriesLabel).where(SeriesLabel.label_id == shared))).all()
        assert {(link.kind, link.position) for link in links} == {("genres", 1), ("keywords", 1)}
        kept = next(link.id for link in links if link.kind == "keywords")
    payload = json.loads(sidecar.read_text())
    assert payload["metadata"]["Genres"] == ["Fantasy", "Noir"]
    assert payload["metadata"]["keywords"] == ["New York, NY", "Noir"]
    assert payload["other"] is True and comic.read_bytes() == before
    await save(
        factory,
        series_id,
        SeriesMetadataEditorReview.model_validate(
            {"mode": "library_only", "edits": {"genres": {"action": "clear"}}}
        ),
    )
    async with factory() as db:
        state = await read_series_refresh_state(db, series_id)
        assert state.series.values.genres is None
        assert any(o.user_override and o.field == "genres" for o in state.series.baseline.origins)
        assert state.series.values.keywords == ("New York, NY", "Noir")
        assert await db.get(SeriesLabel, kept) is not None
        assert await db.scalar(select(IssueLabel.label_id)) == shared
    assert json.loads(sidecar.read_text()) == payload and comic.read_bytes() == before


@pytest.mark.parametrize(
    "key,value",
    [
        ("genres", "Drama, Noir"),
        ("genres", "Action\naction"),
        ("keywords", "one\nONE"),
        ("keywords", "x" * 256),
        ("keywords", "\n".join(map(str, range(129)))),
    ],
)
async def test_series_labels_reject_invalid_lists(managed_series, key, value):
    factory, series_id, _, folder, _ = managed_series
    review = SeriesMetadataEditorReview.model_validate(
        {"edits": {key: {"action": "set", "value": value}}}
    )
    with pytest.raises(ValueError, match="distinct"):
        await save(factory, series_id, review)
    assert not (folder / "series.json").exists()


@pytest.mark.parametrize("locked", [False, True])
async def test_known_compound_respects_a_protected_blank_imprint(managed_series, locked):
    factory, sid, _, _, _ = managed_series
    if locked:
        await save(
            factory,
            sid,
            SeriesMetadataEditorReview.model_validate(
                {"mode": "library_only", "edits": {"imprint": {"action": "clear"}}}
            ),
        )
    await save(
        factory,
        sid,
        SeriesMetadataEditorReview.model_validate(
            {
                "mode": "library_only",
                "edits": {"publisher": {"action": "set", "value": "DC Comics - Vertigo"}},
            }
        ),
    )
    async with factory() as session:
        state = await read_series_refresh_state(session, sid, include_issues=False)
        assert state.series.values.publisher == "DC Comics"
        assert state.series.values.imprint == (None if locked else "Vertigo")
        assert state.series.baseline.values.imprint == state.series.values.imprint


async def test_unrelated_edit_preserves_compound_legacy_owner(managed_series):
    from pullbox.models import Publisher

    factory, sid, _, _, _ = managed_series
    async with factory.begin() as db:
        series = await db.get(Series, sid)
        publisher = Publisher(name="BOOM! - Archaia")
        db.add(publisher)
        await db.flush()
        series.publisher_id = publisher.id
        original_id = publisher.id
    await save(
        factory,
        sid,
        SeriesMetadataEditorReview.model_validate(
            {
                "mode": "library_only",
                "edits": {"description": {"action": "set", "value": "My description"}},
            }
        ),
    )
    async with factory() as db:
        saved = await db.get(Series, sid)
        assert saved.publisher_id == original_id
        assert saved.imprint_id is None


async def test_series_publication_facts_round_trip_without_changing_issues(managed_series):
    from sqlalchemy import select

    from pullbox.models import Imprint, Issue

    factory, series_id, _, folder, comic = managed_series
    fields = {
        "imprint": "Vertigo",
        "country": "US",
        "publication_frequency": "Monthly",
        "year_start_uncertain": "Exact",
        "year_end_uncertain": "Approximate",
        "color": "color",
        "dimensions": "standard Modern Age US",
        "paper_stock": "glossy paper",
        "binding": "saddle-stitched",
        "publication_notes": "First run.\n\nContinued under another title.",
    }
    values = dict(
        fields, country="USA", year_start=1985, year_end=1996, publisher="DC", description="Plot"
    )
    sidecar = folder / "series.json"
    sidecar.write_text(json.dumps({"comicid": 42, "custom": 7, "metadata": {"Color": "old"}}))
    before = comic.read_bytes()
    plan = await save(
        factory,
        series_id,
        SeriesMetadataEditorReview.model_validate(
            {"edits": {name: {"action": "set", "value": value} for name, value in values.items()}}
        ),
    )
    async with factory() as session:
        assert (await run_series_editor_target(session, plan, 0))["outcome"] == "saved"
        series = await session.get(Series, series_id)
        imprint = await session.get(Imprint, series.imprint_id)
        assert imprint.name == "Vertigo" and imprint.publisher_id == series.publisher_id
        assert series.year_start_uncertain is False and series.year_end_uncertain is True
        assert series.description == "Plot"
        for key in fields.keys() - {"imprint", "year_start_uncertain", "year_end_uncertain"}:
            assert getattr(series, key) == fields[key]
        issue = await session.scalar(select(Issue).where(Issue.series_id == series_id))
        assert issue.imprint_id is None and issue.publication_frequency is None
        editor = await prepare_series_editor(session, series_id, SeriesMetadataEditorReview())
    data = json.loads(sidecar.read_text())
    assert data["custom"] == 7 and data["metadata"]["Color"] == "color"
    assert data["metadata"]["country"] == "US"
    assert data["metadata"]["year_start_uncertain"] is False
    assert data["metadata"]["year_end_uncertain"] is True
    assert data["metadata"]["publication_notes"] == fields["publication_notes"]
    assert comic.read_bytes() == before
    rows = {f.key.removeprefix("series."): f for f in editor.preview.editor_fields}
    for key, expected in fields.items():
        assert rows[key].overridden and rows[key].current == expected
        assert rows[key].current_source_label == "Custom"
        assert [s.value for s in rows[key].sources if s.token != "library"] == [expected]
    await save(
        factory,
        series_id,
        SeriesMetadataEditorReview.model_validate(
            {"mode": "library_only", "edits": {k: {"action": "clear"} for k in fields}}
        ),
    )
    async with factory() as session:
        state = await read_series_refresh_state(session, series_id, include_issues=False)
        assert all(getattr(state.series.values, key) is None for key in fields)
        assert fields.keys() <= {o.field for o in state.series.baseline.origins if o.user_override}
    assert json.loads(sidecar.read_text()) == data


@pytest.mark.parametrize(
    "key,value",
    [
        ("imprint", "Unowned"),
        ("year_start_uncertain", "Exact"),
        ("year_end_uncertain", "Approximate"),
        ("country", "a\nb"),
        ("color", "a" * 256),
        ("publication_notes", "a" * 20001),
        ("year_start_uncertain", "maybe"),
    ],
)
async def test_series_publication_rejects_incomplete_or_invalid_data(managed_series, key, value):
    factory, series_id, _, folder, _ = managed_series
    review = SeriesMetadataEditorReview.model_validate(
        {"edits": {key: {"action": "set", "value": value}}}
    )
    with pytest.raises(ValueError):
        await save(factory, series_id, review)
    assert not (folder / "series.json").exists()


async def test_publication_titles_do_not_become_matching_aliases(managed_series):
    factory, series_id, _, folder, comic = managed_series
    sidecar = folder / "series.json"
    sidecar.write_text(json.dumps({"ComicID": 42, "publication_titles": "custom data"}))
    original = comic.read_bytes(), comic.stat().st_mtime_ns
    aliases = ["Matching alias"]
    titles = [{"name": "Le Port", "language": "fr"}, {"name": "Le Port", "language": "en"}]
    async with factory.begin() as session:
        (await session.get(Series, series_id)).alternate_names = aliases

    async def preview():
        async with factory() as session:
            result = await prepare_series_editor(session, series_id, SeriesMetadataEditorReview())
        field = next(
            (f for f in result.preview.editor_fields if f.key == "series.publication_titles"), None
        )
        assert field is not None and field.editable
        return result, field

    base, field = await preview()
    assert not field.current and not any(s.value for s in field.sources)
    for choice, expected, pinned in (
        ({"action": "set", "value": titles}, titles, True),
        ({"action": "reset"}, titles, False),
        ({"action": "clear"}, None, True),
    ):
        review = SeriesMetadataEditorReview.model_validate(
            {"edits": {"publication_titles": choice}}
        )
        async with factory() as session:
            previous = sidecar.read_bytes()
            await prepare_series_editor(session, series_id, review)
            assert sidecar.read_bytes() == previous
        plan = await save(factory, series_id, review)
        async with factory() as session:
            assert (await run_series_editor_target(session, plan, 0))["outcome"] == "saved"
            assert (await session.get(Series, series_id)).alternate_names == aliases
        saved, field = await preview()
        assert field.current == ("Le Port (fr)\nLe Port (en)" if expected else "")
        assert field.overridden == pinned
        assert saved.snapshot.identities == base.snapshot.identities
        doc = json.loads(sidecar.read_bytes())
        assert doc["pullbox"]["snapshot"]["values"].get("publication_titles") == expected
        assert doc["pullbox"]["aliases"] == aliases and doc["publication_titles"] == "custom data"
        assert (comic.read_bytes(), comic.stat().st_mtime_ns) == original


async def test_publication_titles_can_be_restored_from_a_verified_sidecar(managed_series):
    factory, series_id, _, folder, comic = managed_series
    titles = [{"name": "The Harbor", "language": "en"}, {"name": "Le Port", "language": "fr"}]
    original = comic.read_bytes(), comic.stat().st_mtime_ns

    def edit(choice, *, mode="library_and_sidecars"):
        return SeriesMetadataEditorReview.model_validate(
            {"mode": mode, "edits": {"publication_titles": choice}}
        )

    plan = await save(factory, series_id, edit({"action": "set", "value": titles}))
    async with factory() as session:
        assert (await run_series_editor_target(session, plan, 0))["outcome"] == "saved"
    sidecar = folder / "series.json"
    before = sidecar.read_bytes(), sidecar.stat().st_mtime_ns
    await save(factory, series_id, edit({"action": "clear"}, mode="library_only"))
    async with factory() as session:
        editor = await prepare_series_editor(session, series_id, SeriesMetadataEditorReview())
        field = next(
            f for f in editor.preview.editor_fields if f.key == "series.publication_titles"
        )
        assert not field.current and field.overridden
        source = next(s for s in field.sources if s.value == "The Harbor (en)\nLe Port (fr)")
        assert source.label == f"series.json ({folder.name})"
    restored = await save(factory, series_id, edit({"action": "sidecar", "source": source.token}))
    assert restored.snapshot.values.publication_titles == plan.snapshot.values.publication_titles
    async with factory() as session:
        reopened = await prepare_series_editor(session, series_id, SeriesMetadataEditorReview())
        draft = next(f for f in reopened.preview.editor_fields if f.key == field.key)
        assert [entry.model_dump() for entry in draft.title_draft] == titles
        assert draft.overridden
    assert (sidecar.read_bytes(), sidecar.stat().st_mtime_ns) == before
    assert (comic.read_bytes(), comic.stat().st_mtime_ns) == original


async def test_series_language_from_sidecar_round_trips_without_relabeling_titles(managed_series):
    factory, series_id, _, folder, _ = managed_series
    sidecar = folder / "series.json"
    sidecar.write_text(json.dumps({"ComicID": 42, "Language": "fr-CA"}))
    async with factory() as session:
        plan = await prepare_series_editor(session, series_id, SeriesMetadataEditorReview())
        field = next(f for f in plan.preview.editor_fields if f.key == "series.language")
        source = next(s for s in field.sources if s.token != "library")
        assert source.value == "fr"
    titles = [{"name": "The Harbor", "language": "en"}]
    edits = {
        "language": {"action": "sidecar", "source": source.token},
        "publication_titles": {"action": "set", "value": titles},
    }
    review = SeriesMetadataEditorReview.model_validate({"edits": edits})
    plan = await save(factory, series_id, review)
    async with factory() as session:
        assert (await run_series_editor_target(session, plan, 0))["outcome"] == "saved"
        assert (await session.get(Series, series_id)).language == "fr"
        saved = (await read_series_refresh_state(session, series_id)).series.baseline
        assert next(o for o in saved.origins if o.field == "language").copied_from == "series.json"
    data = json.loads(sidecar.read_bytes())
    values = data["pullbox"]["snapshot"]["values"]
    assert data["Language"] == data["language"] == values["language"] == "fr"
    assert values["publication_titles"] == titles


async def test_language_reconciliation_rejects_stale_preview_before_applying(managed_series):
    factory, series_id, _, folder, comic = managed_series
    original = comic.read_bytes(), comic.stat().st_mtime_ns
    edit = {"action": "set", "value": "fr", "protect_from_refresh": False}
    review = SeriesMetadataEditorReview.model_validate(
        {"mode": "library_only", "edits": {"language": edit}}
    )
    await save(factory, series_id, review)
    async with factory.begin() as db:
        (await db.get(Series, series_id)).language = "French"
    async with factory() as db:
        preview = await language_reconciliation.preview(db)
        selected = [str(series_id)]
        assert preview.ready_ids == selected
        stale = preview.confirmation(5)
    async with factory.begin() as db:
        (await db.get(Series, series_id)).language = "fr-CA"
    async with factory() as db:
        with pytest.raises(ValueError, match="stale"):
            await language_reconciliation.apply(db, 5, stale, selected)
        assert (await db.get(Series, series_id)).language == "fr-CA"
        token = (await language_reconciliation.preview(db)).confirmation(5)
    async with factory.begin() as db:
        assert await language_reconciliation.apply(db, 5, token, selected) == 1
    async with factory() as db:
        state = (await read_series_refresh_state(db, series_id)).series
        assert state.values.language == state.baseline.values.language == "fr"
        assert "language" not in state.overrides
    assert not (folder / "series.json").exists()
    assert (comic.read_bytes(), comic.stat().st_mtime_ns) == original


async def test_series_volume_and_language_columns_round_trip_and_clear(managed_series):
    from sqlalchemy import select

    factory, series_id, _, folder, comic = managed_series
    original = comic.read_bytes(), comic.stat().st_mtime_ns
    facts = {"volume": "02", "volume_count": 7, "language": "fr"}
    for clear in (False, True):
        edits = {
            key: {"action": "clear"} if clear else {"action": "set", "value": value}
            for key, value in facts.items()
        }
        await save(
            factory,
            series_id,
            SeriesMetadataEditorReview.model_validate({"mode": "library_only", "edits": edits}),
        )
        async with factory() as session:
            expected = (None, None, None) if clear else ("02", 7, "fr")
            row = await session.execute(
                select(Series.volume, Series.volume_count, Series.language).where(
                    Series.id == series_id
                )
            )
            assert tuple(row.one()) == expected
            state = (await read_series_refresh_state(session, series_id)).series
            assert tuple(getattr(state.values, field) for field in facts) == expected
            assert {o.field for o in state.baseline.origins if o.user_override} >= facts.keys()
    assert not (folder / "series.json").exists()
    assert (comic.read_bytes(), comic.stat().st_mtime_ns) == original


async def test_total_volumes_is_a_series_correction_not_an_issue_count(managed_series):
    factory, series_id, _, folder, comic = managed_series
    sidecar = folder / "series.json"
    sidecar.write_text(json.dumps({"ComicID": 42, "VolumeCount": 3, "custom": {"VolumeCount": 8}}))
    original = comic.read_bytes(), comic.stat().st_mtime_ns
    async with factory() as session:
        prepared = await prepare_series_editor(session, series_id, SeriesMetadataEditorReview())
        field = next(
            (f for f in prepared.preview.editor_fields if f.key == "series.volume_count"), None
        )
        assert field is not None and field.editable and field.input_type == "number"
        source = next(s.token for s in field.sources if s.value == "3")
    count = prepared.snapshot.values.issue_count
    for choice, expected in (
        ({"action": "sidecar", "source": source}, 3),
        ({"action": "set", "value": 5}, 5),
        ({"action": "clear"}, None),
    ):
        review = SeriesMetadataEditorReview.model_validate({"edits": {"volume_count": choice}})
        plan = await save(factory, series_id, review)
        async with factory() as session:
            assert (await run_series_editor_target(session, plan, 0))["outcome"] == "saved"
            reopened = await prepare_series_editor(session, series_id, SeriesMetadataEditorReview())
            current = next(f for f in reopened.preview.editor_fields if f.key == field.key)
            assert current.current == ("" if expected is None else str(expected))
            assert (await session.get(Series, series_id)).volume_count == expected
            assert current.overridden
        data = json.loads(sidecar.read_bytes())
        assert data["VolumeCount"] == data["volume_count"] == expected
        assert data["custom"]["VolumeCount"] == 8 and data["ComicID"] == 42
        assert (
            data["total_issues"] == count
            and plan.snapshot.values.volume == prepared.snapshot.values.volume
        )
        assert (comic.read_bytes(), comic.stat().st_mtime_ns) == original
    for invalid in (0, -1, 2**31, "two"):
        review = SeriesMetadataEditorReview.model_validate(
            {"edits": {"volume_count": {"action": "set", "value": invalid}}}
        )
        async with factory() as session:
            with pytest.raises(ValueError, match="valid total volumes"):
                await prepare_series_editor(session, series_id, review)


async def test_selected_fields_sidecar_and_replay_leave_comic_and_identity_untouched(
    managed_series,
):
    factory, series_id, _, folder, comic = managed_series
    original_comic = comic.read_bytes(), comic.stat()
    sidecar = folder / "series.json"
    sidecar.write_text(json.dumps({"comicid": 42, "custom": {"description": "Keep note"}}))
    review = SeriesMetadataEditorReview.model_validate(
        {
            "edits": {
                "title": {"action": "set", "value": "Reviewed display title"},
                "description": {"action": "set", "value": "Reviewed summary"},
                "language": {"action": "set", "value": "en"},
            }
        }
    )
    plan = await save(factory, series_id, review)
    async with factory() as session:
        result = await run_series_editor_target(session, plan, 0)
    assert result["outcome"] == "saved", result
    content = json.loads(sidecar.read_bytes())
    assert content["custom"]["description"] == "Keep note"
    assert content["pullbox"]["snapshot"] == plan.snapshot.model_dump(mode="json")
    first = sidecar.read_bytes(), sidecar.stat()
    async with factory() as session:
        replay = await run_series_editor_target(session, plan, 0)
        series = await session.get(Series, series_id)
        assert series.path == str(folder)
        assert series.comicvine_id == 42
        assert series.title == "Reviewed display title"
    assert replay["outcome"] == "saved", replay
    assert (sidecar.read_bytes(), sidecar.stat()) == first
    assert (comic.read_bytes(), comic.stat()) == original_comic


async def test_changed_sidecar_is_not_overwritten_after_library_save(managed_series):
    factory, series_id, _, folder, comic = managed_series
    plan = await save(
        factory,
        series_id,
        SeriesMetadataEditorReview.model_validate(
            {
                "edits": {
                    "title": {"action": "set", "value": "Reviewed title"},
                }
            }
        ),
    )
    sidecar = folder / "series.json"
    sidecar.write_text('{"custom":"Created after approval"}')
    before = sidecar.read_bytes(), comic.read_bytes()
    async with factory() as session:
        result = await run_series_editor_target(session, plan, 0)
    assert result["outcome"] == "failed"
    assert (sidecar.read_bytes(), comic.read_bytes()) == before
    async with factory() as session:
        assert (await session.get(Series, series_id)).title == "Reviewed title"


async def test_empty_library_source_cannot_pin_an_absent_series_value(managed_series):
    factory, series_id, _, folder, comic = managed_series
    before = comic.read_bytes(), comic.stat().st_mtime_ns
    review = SeriesMetadataEditorReview.model_validate(
        {"edits": {"description": {"action": "library"}}}
    )
    async with factory() as session:
        result = await prepare_series_editor(session, series_id, review)
        assert not result.preview.editor_changed and not result.preview.ready
        title = next(field for field in result.preview.editor_fields if field.key == "series.title")
        assert title.current and title.current_source_label == "Library"
        assert len(result.state.series.identities) == 3
        assert not any(
            o.field == "description" and o.user_override for o in result.snapshot.origins
        )
    assert not (folder / "series.json").exists()
    assert (comic.read_bytes(), comic.stat().st_mtime_ns) == before


async def test_clear_and_override_reset_survive_database_round_trip(managed_series):
    factory, series_id, _, folder, comic = managed_series
    original = comic.read_bytes(), comic.stat()
    await save(
        factory,
        series_id,
        SeriesMetadataEditorReview.model_validate(
            {
                "mode": "library_only",
                "edits": {
                    "description": {"action": "clear"},
                    "year_end": {"action": "library"},
                    "title": {"action": "set", "value": "My title"},
                },
            }
        ),
    )
    source = MetadataSource.COMICVINE_API
    candidate = row(source).model_copy(
        update={"title": "Provider title", "description": "Provider summary", "year_end": 2026}
    )

    async def assembled():
        async with factory() as session:
            state = await read_series_refresh_state(session, series_id, include_issues=False)
        return assemble_metadata(
            MetadataEntityKind.SERIES,
            state.series.identities,
            [candidate],
            [runtime(source).policy],
            now=datetime.now(UTC),
            current=state.series.values,
            previous=state.series.baseline,
            overrides=state.series.overrides,
            replace_managed=True,
        )

    protected = await assembled()
    assert protected.values.title == "My title"
    assert protected.values.description is None
    assert protected.values.year_end == 2026
    await save(
        factory,
        series_id,
        SeriesMetadataEditorReview.model_validate(
            {
                "mode": "library_only",
                "edits": {"description": {"action": "reset"}},
            }
        ),
    )
    refreshed = await assembled()
    assert refreshed.values.title == "My title"
    assert refreshed.values.description == "Provider summary"
    await save(
        factory,
        series_id,
        SeriesMetadataEditorReview.model_validate(
            {
                "mode": "library_only",
                "edits": {
                    "title": {
                        "action": "set",
                        "value": "My unlocked title",
                        "protect_from_refresh": False,
                    }
                },
            }
        ),
    )
    async with factory() as session:
        assert (await session.get(Series, series_id)).title == "My unlocked title"
        review = SeriesMetadataEditorReview(mode="library_only")
        preview = (await prepare_series_editor(session, series_id, review)).preview
        fields = {field.key: field for field in preview.editor_fields}
        assert fields["series.title"].current_source_label == "Custom"
        assert not fields["series.title"].overridden
        assert fields["series.description"].current_source_label is None
    assert (await assembled()).values.title == "Provider title"
    assert not (folder / "series.json").exists()
    assert (comic.read_bytes(), comic.stat()) == original


async def test_concurrent_library_change_rejects_original_approval(managed_series):
    factory, series_id, _, folder, _ = managed_series
    review = SeriesMetadataEditorReview.model_validate(
        {
            "mode": "library_only",
            "edits": {
                "title": {"action": "set", "value": "Stale correction"},
            },
        }
    )
    async with factory() as session:
        prepared = await prepare_series_editor(session, series_id, review)
    async with factory.begin() as session:
        (await session.get(Series, series_id)).title = "More recent correction"
    async with factory() as session:
        with pytest.raises(ValueError, match="changed"):
            await save_series_editor(session, series_id, review, prepared.preview.review_key)
        await session.rollback()
        assert (await session.get(Series, series_id)).title == "More recent correction"
    assert not (folder / "series.json").exists()
