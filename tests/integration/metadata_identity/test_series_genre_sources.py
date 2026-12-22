"""Only an exact series detail can supply parent genres to the metadata cascade."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from pullbox.core.metadata_identity import MetadataSource
from pullbox.providers.metadata.metron_normalization import issue_detail, series
from pullbox.schemas.metadata_sources import LocgPriority
from pullbox.services import metadata_enrichment
from pullbox.services.metadata_assembly import assemble_metadata, supplement
from pullbox.services.metadata_read_cache import MetadataReadCache
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
from pullbox.services.series_editor_sources import _values
from tests.ui.test_enrichment_jobs import seed_cached_details


def detail():
    return series(
        {
            "id": 42,
            "name": "Example",
            "genres": [{"id": 7, "name": "Sci-Fi"}, {"id": 12, "name": "Super-Hero"}],
        },
        detail=True,
    )


def test_verified_genres_are_series_choices_not_issue_values():
    profile = detail()
    assert _values(profile)["genres"] == "Science Fiction\nSuperhero"
    assert profile.genre_ids == ("7", "12")
    issue = issue_detail(
        {"id": 2, "number": "1", "series": {"id": 42, "genres": [{"id": 7, "name": "Sci-Fi"}]}}
    )
    assert "genres" not in issue.list_choices


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "Crime",
        [{"id": 5, "name": "A,B"}],
        [{"id": 1, "name": "Crime"}, {"id": 1, "name": "History"}],
    ],
)
def test_bad_genre_lists_do_not_discard_other_details(bad):
    profile = series({"id": 42, "name": "Example", "genres": bad}, detail=True)
    assert profile.title == "Example" and not profile.genres


async def test_cache_priority_and_provenance(identity_probe_db, monkeypatch):
    _, factory, _ = identity_probe_db
    sid, _ = await seed_cached_details(factory, MetadataSource.METRON_API, priority=5)
    now = datetime.now(UTC)
    monkeypatch.setattr(MetadataReadCache, "peek_series", AsyncMock(return_value=(now, detail())))
    async with factory() as db:
        preview = await metadata_enrichment.preview_series_enrichment(
            db,
            sid,
            target=0,
            catalog=metadata_enrichment.EnrichmentCatalog.LOCAL_CACHED,
        )
        assert any(item.key == "genres" for item in preview.records[0].proposals)
        await metadata_enrichment.save_reviewed_enrichment(db, preview)
        await db.commit()
        state = await read_series_refresh_state(db, sid, include_issues=False)
        assert state.series.values.genres == ("Science Fiction", "Superhero")
        saved = state.series.baseline
        origin = next(o for o in saved.origins if o.field == "genres")
        assert origin.managed_source == MetadataSource.METRON_API
        for rank, expected in [(1000, saved.values.genres), (0, ("Crime",))]:
            policies = [
                p.model_copy(
                    update={"locg_priority": LocgPriority(priority=rank, domain_priorities={})}
                )
                for p in state.policies
            ]
            assert (
                supplement(saved, {"genres": ("Crime",)}, now, policies).values.genres == expected
            )
        locked = saved.model_copy(
            update={
                "origins": (
                    origin.model_copy(update={"provider_managed": False, "user_override": True}),
                )
            }
        )
        assert (
            supplement(locked, {"genres": ("Crime",)}, now, policies).values.genres
            == saved.values.genres
        )
        # A verified standalone parent supplies genres without claiming the parent series.
        monkeypatch.setattr("pullbox.services.metadata_assembly.locg_enabled", lambda: True)
        parent = supplement(saved, {"genres": ("Crime",)}, now, policies)
        for linked, expected in [(True, ("Crime",)), (False, saved.values.genres)]:
            refreshed = assemble_metadata(
                parent.entity_kind,
                parent.identities,
                [detail()],
                policies,
                now=now,
                previous=parent,
                replace_managed=True,
                fields=frozenset({"genres"}),
                verified_edition_parent=linked,
            )
            assert refreshed.values.genres == expected
