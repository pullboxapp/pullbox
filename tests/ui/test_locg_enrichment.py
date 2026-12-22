"""Use verified LOCG cache evidence without opening the experimental website reader."""

import re
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select, update

from pullbox.config import get_settings
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.locg import (
    CatalogPage,
    IssueDetails,
    Publication,
    SeriesHit,
    SeriesPage,
)
from pullbox.services.editor_observations import issue_bindings
from pullbox.services.locg_cache import LocgStore
from pullbox.services.metadata_baselines import load_metadata_baseline
from pullbox.services.metadata_credits import read_issue_credits
from pullbox.services.metadata_enrichment import (
    EnrichmentCatalog,
    EnrichmentFields,
    apply_series_enrichment,
    preview_series_enrichment,
)
from tests.ui.test_enrichment_jobs import (
    LIBRARY_FORM,
    URL,
    apply,
    forbid_online,
    post,
)
from tests.ui.test_enrichment_jobs import (
    manager as manager,
)
from tests.ui.test_utilities_enrichment import catalog as catalog
from tests.ui.test_utilities_enrichment import seed

pytest_plugins = ["conftest_security"]
CACHED = EnrichmentCatalog.LOCAL_CACHED
PAGE = Publication(id=1511525, title="Absolute Batman #18", slug="absolute-batman-18")
DATE = date(2026, 3, 11)


async def test_overview_preview_and_queue_controls(
    cached, sec_app, sec_db, authenticated_client, monkeypatch, manager
):
    from pullbox.services import locg_overviews
    from tests.ui.test_enrichment_jobs import headers

    monkeypatch.setattr(locg_overviews, "locg_enabled", lambda: True)
    monkeypatch.setattr("pullbox.core.metadata_proxy.locg_enabled", lambda: True)
    sec_app.state.locg_overviews = locg_overviews.OverviewQueue(sec_db, object())
    async with sec_db.begin() as db:
        link = await db.scalar(select(SeriesExternalIdentity))
        link.resource_url = "https://leagueofcomicgeeks.com/comics/series/178012/absolute-batman"
    client = authenticated_client
    path = URL + "/locg-overviews"
    assert path in (await client.get(URL)).text
    page = await client.get(path)
    button = ">Retrieve missing Overviews</button>"
    assert "Absolute Batman" in page.text and button in page.text
    token = re.search(r'name="preview_token" value="([a-f0-9]{64})"', page.text)[1]
    assert await post(client, path, preview_token=token) == path
    async with sec_db() as db:
        job = await locg_overviews.latest(db)
        assert job.sync_fields["sync_scope"] == "overviews"
        assert "pending" not in job.sync_fields
    for action in ("pause", "resume", "cancel"):
        page = await client.get(path)
        assert "Manage in Queue" in page.text and button not in page.text
        result = await client.post(
            f"/api/v1/utilities/jobs/{job.id}/{action}", headers=headers(client)
        )
        assert result.status_code == 200, result.text
    assert button in (await client.get(path)).text


@pytest.fixture
async def cached(sec_db, monkeypatch):
    forbid_online(monkeypatch)
    settings = get_settings().model_copy(update={"metadata_locg_experimental_enabled": True})
    monkeypatch.setattr("pullbox.services.metadata_enrichment.get_settings", lambda: settings)
    async with sec_db.begin() as db:
        series = Series(title="Absolute Batman", sort_title="Absolute Batman")
        db.add(series)
        await db.flush()
        issue = Issue(series_id=series.id, issue_number=18, issue_number_text="18", title="Keep")
        db.add(issue)
        await db.flush()
        sid, iid = series.id, issue.id
        attrs = dict(
            identity_namespace="locg", verification_state="verified", evidence_kind="user_selection"
        )
        db.add(SeriesExternalIdentity(series_id=sid, external_id="178012", **attrs))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="1511525", **attrs))
        await db.flush()
        binding = (await issue_bindings(db, iid, sid))[IdentityNamespace.LOCG]
    store = LocgStore(sec_db)
    await store.save_search(
        "Absolute Batman",
        SeriesPage(
            items=(SeriesHit(id=178012, title="Absolute Batman", year=2024, publisher="DC"),),
            total=1,
        ),
    )
    await store.save_detail(
        178012,
        PAGE,
        IssueDetails(
            page_count=28, description="LOCG synopsis", release_date=DATE.isoformat(), price="$4.99"
        ),
        datetime.now(UTC),
        binding,
    )
    return sid, iid


async def test_locg_verified_overview_in_cached_preview(cached, sec_db):
    from pullbox.providers.metadata.locg import SeriesOverview
    from pullbox.services.locg_series_editor import remember_selection

    sid, _ = cached
    async with sec_db.begin() as db:
        await remember_selection(
            db,
            sid,
            SeriesHit(
                id=178012,
                title="Absolute Batman",
                publisher="DC",
                year=2024,
                overview=SeriesOverview(
                    genres="Crime\nMystery",
                    keywords="Monsters\nPixel Age",
                    archive_format="Limited Series",
                ),
            ),
        )
    async with sec_db() as db:
        preview = await preview_series_enrichment(db, sid, catalog=CACHED)
        assert {p.key: p.value for p in preview.records[0].proposals} == {
            "genres": "Crime; Mystery",
            "keywords": "Monsters; Pixel Age",
            "archive_format": "Limited Series",
            "publisher": "DC",
            "year_start": "2024",
        }


async def test_locg_preview_and_library_job_are_cache_only(
    cached, sec_db, authenticated_client, manager
):
    sid, iid = cached
    client = authenticated_client
    async with sec_db() as db:
        assert not (await preview_series_enrichment(db, sid)).proposal_count
        preview = await preview_series_enrichment(db, sid, catalog=CACHED)
        assert {p.key: p.value for r in preview.records for p in r.proposals} == {
            "publisher": "DC",
            "year_start": "2024",
            "description": "LOCG synopsis",
            "page_count": "28",
            "store_date": DATE.isoformat(),
        }
        assert (await db.get(Issue, iid)).page_count is None
    estimate = await client.get(URL, params={"by": "library", "catalog": "local_cached"})
    assert "LOCG (experimental)" in estimate.text
    assert "Linked issues: 1 of 1" in " ".join(re.sub(r"<[^>]*>", "", estimate.text).split())
    path = await post(client, URL + "/library", **{**LIBRARY_FORM, "catalog": "local_cached"})
    await manager.dispatch_next()
    result = await client.get(path)
    assert "LOCG (cached)" in result.text and "5 suggested values" in result.text
    applied = await apply(client, path)
    await manager.dispatch_next()
    assert "Filled 5 missing values" in (await client.get(applied)).text
    async with sec_db() as db:
        issue = await db.get(Issue, iid)
        assert (issue.title, issue.page_count, issue.store_date) == ("Keep", 28, DATE)
        assert (await db.get(Series, sid)).year_start == 2024
        saved = await load_metadata_baseline(db, MetadataEntityKind.ISSUE, iid)
        assert {
            o.field
            for o in saved.snapshot.origins
            if o.copied_from == "locg" and o.provider_managed
        } == {"description", "store_date", "page_count"}
        assert not (await preview_series_enrichment(db, sid, catalog=CACHED)).proposal_count


@pytest.mark.parametrize(
    "case", ["expired", "disabled", "parent", "revision", "number", "variant", "malformed"]
)
async def test_recheck_locg_before_applying(cached, sec_db, monkeypatch, case):
    sid, iid = cached
    fields = EnrichmentFields(("pages",))
    async with sec_db() as db:
        original = await preview_series_enrichment(db, sid, catalog=CACHED, fields=fields)
        assert original.proposal_count == 1
        token = original.confirmation(8)
    async with sec_db.begin() as db:
        if case == "disabled":
            settings = get_settings().model_copy(
                update={"metadata_locg_experimental_enabled": False}
            )
            monkeypatch.setattr(
                "pullbox.services.metadata_enrichment.get_settings", lambda: settings
            )
        elif case == "parent":
            await db.execute(update(SeriesExternalIdentity).values(external_id="777"))
        elif case == "revision":
            await db.execute(
                update(IssueExternalIdentity).values(revision=IssueExternalIdentity.revision + 1)
            )
        else:
            row = await db.scalar(select(Entry).where(Entry.cache_key == "178012:1511525"))
            if case == "expired":
                row.fetched_at = datetime.now(UTC) - timedelta(days=31)
            elif case == "malformed":
                row.payload = {"parent": 178012}
            else:
                change = (
                    {"variant_of": 123} if case == "variant" else {"title": "Absolute Batman #17"}
                )
                row.payload = {**row.payload, "row": {**row.payload["row"], **change}}
    async with sec_db() as db:
        assert not (
            await preview_series_enrichment(db, sid, catalog=CACHED, fields=fields)
        ).proposal_count
        with pytest.raises(ValueError, match="suggestions changed"):
            await apply_series_enrichment(db, sid, 1, 8, token, fields=fields, catalog=CACHED)
        assert (await db.get(Issue, iid)).page_count is None


async def test_cached_locg_characters_apply_offline_without_character_card_universes(
    cached, sec_db
):
    sid, iid = cached
    detail = IssueDetails.model_validate(
        {"characters": ["Jo", "Sam"], "universes": [{"name": "Earth-01"}], "page_count": 30}
    )
    await LocgStore(sec_db).save_detail(178012, PAGE, detail, datetime.now(UTC))
    fields = EnrichmentFields.parse("appearances")
    async with sec_db() as db:
        result = await preview_series_enrichment(db, sid, catalog=CACHED, fields=fields)
        assert [(p.key, p.value, p.source) for p in result.records[0].proposals] == [
            ("characters", "Jo; Sam", "LOCG (cached)"),
        ]
        await apply_series_enrichment(
            db, sid, 1, 8, result.confirmation(8), catalog=CACHED, fields=fields
        )
        await db.commit()
    async with sec_db() as db:
        assert not (
            await preview_series_enrichment(db, sid, catalog=CACHED, fields=fields)
        ).proposal_count
        assert (await db.get(Issue, iid)).page_count is None


async def test_cached_locg_credits_recheck_before_apply_and_never_extend(cached, sec_db):
    sid, iid = cached
    fields = EnrichmentFields.parse("credits")
    store = LocgStore(sec_db)

    async def stash(role):
        detail = IssueDetails(credits=[{"name": "Lee", "role": role}], page_count=28)
        await store.save_detail(178012, PAGE, detail, datetime.now(UTC))

    await stash("Artist")
    async with sec_db() as db:
        assert not (await preview_series_enrichment(db, sid, fields=fields)).proposal_count
        page = await preview_series_enrichment(db, sid, catalog=CACHED, fields=fields)
        assert [(p.key, p.value, p.source) for p in page.records[0].proposals] == [
            ("credits", "Lee (artist)", "LOCG (cached)"),
        ]
        assert not await read_issue_credits(db, [iid])
    await stash("Writer")
    async with sec_db() as db:
        with pytest.raises(ValueError, match="suggestions changed"):
            await apply_series_enrichment(
                db, sid, 1, 8, page.confirmation(8), catalog=CACHED, fields=fields
            )
        page = await preview_series_enrichment(db, sid, catalog=CACHED, fields=fields)
        await apply_series_enrichment(
            db, sid, 1, 8, page.confirmation(8), catalog=CACHED, fields=fields
        )
        await db.commit()

    await stash("Writer, Artist")
    async with sec_db() as db:
        assert not (
            await preview_series_enrichment(db, sid, catalog=CACHED, fields=fields)
        ).proposal_count
        credits = (await read_issue_credits(db, [iid]))[iid]
        assert [(c.name, c.role) for c in credits] == [("Lee", "writer")]
        saved = await load_metadata_baseline(db, MetadataEntityKind.ISSUE, iid)
        (source,) = saved.snapshot.origins
        assert (
            source.field == "credits" and source.copied_from == "locg" and source.provider_managed
        )
        assert (await db.get(Issue, iid)).catalog_pages is None


async def test_catalog_date_requires_active_generation_and_exact_issue(cached, sec_db):
    sid, iid = cached
    async with sec_db.begin() as db:
        await db.execute(update(Entry).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    store = LocgStore(sec_db)
    first = CatalogPage(
        series_id=178012,
        offset=0,
        total=2,
        more=True,
        items=(Publication(id=22, title="Absolute Batman #18"),),
    )
    second = CatalogPage(
        series_id=178012, offset=1, total=2, items=(PAGE.model_copy(update={"store_date": DATE}),)
    )
    await store.save_page(first, "one")
    await store.save_page(second, "one")
    async with sec_db() as db:
        result = await preview_series_enrichment(db, sid, catalog=CACHED, target=iid)
        assert [(p.key, p.value) for p in result.records[0].proposals] == [
            ("store_date", DATE.isoformat())
        ]
    await store.save_page(first, "two")
    async with sec_db() as db:
        assert not (
            await preview_series_enrichment(db, sid, catalog=CACHED, target=iid)
        ).proposal_count


@pytest.mark.parametrize("prefer_locg", [False, True])
async def test_configured_catalog_wins_and_cleared_fields_stay_empty(
    cached, sec_db, catalog, prefer_locg
):
    from pullbox.schemas.metadata_sources import SourcePriorityWrite
    from pullbox.services.metadata_sources import read_source_policies, save_source_priorities

    sid = await seed(sec_db, 5)
    async with sec_db.begin() as db:
        if prefer_locg:
            policies = await read_source_policies(db)
            await save_source_priorities(
                db,
                SourcePriorityWrite(
                    order=["locg", *(p.source for p in policies)],
                    revisions={p.source: p.revision for p in policies},
                ),
            )
        attrs = dict(
            identity_namespace="locg", verification_state="verified", evidence_kind="user_selection"
        )
        db.add(SeriesExternalIdentity(series_id=sid, external_id="321", **attrs))
        for number in (1, 5):
            iid = await db.scalar(
                select(Issue.id).where(Issue.series_id == sid, Issue.issue_number == number)
            )
            db.add(IssueExternalIdentity(issue_id=iid, external_id=str(600 + number), **attrs))
    for number in (1, 5):
        await LocgStore(sec_db).save_detail(
            321,
            Publication(id=600 + number, title=f"Gap Finder #{number}", slug=f"gap-{number}"),
            IssueDetails(
                description="Fallback",
                page_count=88,
                release_date=DATE.isoformat(),
                credits=[{"name": "LOCG writer", "role": "Writer"}] if number == 5 else None,
            ),
            datetime.now(UTC),
        )
    async with sec_db() as db:
        result = await preview_series_enrichment(db, sid, catalog=CACHED)
        assert {p.key: p.value for p in result.records[1].proposals} == {
            "description": "Fallback" if prefer_locg else "Catalog summary",
            "page_count": "88" if prefer_locg else "37",
            "store_date": DATE.isoformat(),
        }
        assert not result.records[5].proposals
