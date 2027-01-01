"""A reviewed page is an upper bound on what may change, never a write payload."""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_baseline import IssueMetadataBaseline, SeriesMetadataBaseline
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.sources import ComicVineLocalSource
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.schemas.metadata_sources import MetadataFetch, ProviderIssueRead, SourceStatus
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from pullbox.services.metadata_baselines import load_metadata_baseline
from pullbox.services.metadata_credits import read_issue_credits
from pullbox.utilities.models import UtilityJob
from tests.ui.test_utilities_enrichment import LINK, URL, catalog, seed  # noqa: F401

pytest_plugins = ["conftest_security"]
pytestmark = pytest.mark.usefixtures("catalog")
APPLY = URL + "/apply"


async def preview(client, sid, page=1, **scope):
    response = await client.get(URL, params={"series_id": sid, "page": page, **scope})
    assert response.status_code == 200
    token = re.search(r'name="preview_token" value="([^"]+)"', response.text)
    assert token is not None, "Preview needs a signed Apply action"
    return {"series_id": sid, "page": page, "preview_token": token[1], **scope}


async def submit(client, form):
    csrf = AuthService.get_csrf_token_from_session(client.cookies[SESSION_COOKIE_NAME])
    return await client.post(APPLY, data=form, headers={"X-CSRF-Token": csrf})


async def test_enrichment_persists_series_volume_and_language_columns(
    authenticated_client, sec_db, monkeypatch
):
    sid = await seed(sec_db)
    original = ComicVineLocalSource.series

    async def publication(self, identifier, **kwargs):
        result = await original(self, identifier, **kwargs)
        result.data.volume = "IV"
        result.data.language = "fr-CA"
        return result

    monkeypatch.setattr(ComicVineLocalSource, "series", publication)
    page = await authenticated_client.get(URL, params={"series_id": sid, "groups": "publication"})
    assert "fr - French" in page.text
    data = await preview(authenticated_client, sid, groups="publication")
    response = await submit(authenticated_client, data)
    assert "Filled 2 missing values" in response.text
    async with sec_db() as db:
        series = await db.get(Series, sid)
        assert (series.volume, series.language, series.volume_count) == ("IV", "fr", None)
        baseline = await load_metadata_baseline(db, MetadataEntityKind.SERIES, sid)
        assert (baseline.snapshot.values.volume, baseline.snapshot.values.language) == ("IV", "fr")


@pytest.mark.parametrize("change", [None, "pages,credits", "all", "omit"])
async def test_field_groups_page_confirmation_cannot_expand_even_to_an_empty_group(
    authenticated_client, sec_db, change
):
    sid = await seed(sec_db)
    data = await preview(authenticated_client, sid, groups="pages")
    if change == "omit":
        data.pop("groups")
    elif change:
        data["groups"] = change
    response = await submit(authenticated_client, data)
    assert ("Nothing was saved" if change else "Filled 1 missing value") in response.text
    async with sec_db() as db:
        issue = await db.scalar(select(Issue))
        assert issue.page_count == (None if change else 37)
        assert issue.description is None and (await db.get(Series, sid)).description is None
        baseline = await db.scalar(select(IssueMetadataBaseline))
        if not change:
            snapshot = await load_metadata_baseline(db, MetadataEntityKind.ISSUE, issue.id)
            assert {o.field for o in snapshot.snapshot.origins} == {"page_count"}
        else:
            assert baseline is None


@pytest.mark.parametrize("change", ["omit", "all", "gcd_local"])
async def test_catalog_filter_confirmation_cannot_change_even_for_identical_proposals(
    authenticated_client,
    sec_db,
    change,
    catalog,  # noqa: F811
):
    sid = await seed(sec_db)
    data = await preview(authenticated_client, sid, catalog="comicvine_local")
    catalog.clear()
    if change == "omit":
        data.pop("catalog")
    else:
        data["catalog"] = change
    response = await submit(authenticated_client, data)
    assert "Nothing was saved" in response.text and not catalog
    async with sec_db() as db:
        assert (await db.scalar(select(Issue))).page_count is None
        assert (await db.get(Series, sid)).description is None


@pytest.mark.parametrize("change", ["none", "widen", "during_read"])
async def test_owned_only_apply_rechecks_scope_and_never_updates_parent(
    authenticated_client, sec_db, monkeypatch, change
):
    sid = await seed(sec_db, 7)
    async with sec_db.begin() as db:
        issue = await db.scalar(select(Issue).where(Issue.issue_number == 1))
        issue.status = IssueStatus.OWNED
    data = await preview(authenticated_client, sid, owned_only="true")
    if change == "widen":
        data.pop("owned_only")
    if change == "during_read":
        original = ComicVineLocalSource.issue

        async def lose_ownership(*args, **kwargs):
            async with sec_db.begin() as db:
                (await db.get(Issue, issue.id)).status = IssueStatus.SKIPPED
            return await original(*args, **kwargs)

        monkeypatch.setattr(ComicVineLocalSource, "issue", lose_ownership)
    response = await submit(authenticated_client, data)
    assert ("Filled 2 missing values" if change == "none" else "Nothing was saved") in response.text
    async with sec_db() as db:
        assert (await db.get(Series, sid)).description is None
        changed = list(await db.scalars(select(Issue.id).where(Issue.description.is_not(None))))
        assert changed == ([issue.id] if change == "none" else [])


async def test_apply_writes_only_previewed_gaps_and_keeps_provenance(authenticated_client, sec_db):
    sid = await seed(sec_db, 6)
    data = await preview(authenticated_client, sid)
    result = await submit(authenticated_client, {**data, "title": "not previewed"})
    assert result.status_code == 200 and "Filled 3 missing values" in result.text
    assert 'name="preview_token"' not in result.text
    replay = await submit(authenticated_client, data)
    assert "Nothing was saved" in replay.text
    async with sec_db() as session:
        series = await session.get(Series, sid)
        assert series.title == "Gap Finder" and series.description == "Catalog overview"
        first, *others = list(await session.scalars(select(Issue).order_by(Issue.issue_number)))
        assert first.title == "Already set" and first.description == "Catalog summary"
        assert first.page_count == 37 and first.content_rating is None
        assert all(row.description is None and row.title is None for row in others)
        assert others[3].page_count == 0
        saved = await load_metadata_baseline(session, MetadataEntityKind.ISSUE, first.id)
        assert saved.revision == 1
        assert {
            o.field for o in saved.snapshot.origins if o.source == MetadataSource.COMICVINE_LOCAL
        } == {"description", "page_count"}
        assert await session.scalar(select(func.count()).select_from(UtilityJob)) == 0
    refreshed = await authenticated_client.get(URL, params={"series_id": sid})
    assert "0 suggested values" in refreshed.text and 'name="preview_token"' not in refreshed.text


@pytest.mark.parametrize("change", ["field", "source", "parent", "catalog", "page", "token"])
async def test_changed_preview_stops_the_whole_page(
    authenticated_client, sec_db, monkeypatch, change
):
    sid = await seed(sec_db, 1)
    data = await preview(authenticated_client, sid)
    async with sec_db.begin() as session:
        if change == "field":
            (await session.scalar(select(Issue))).description = "Just edited"
        elif change == "source":
            session.add(MetadataSourceConfig(source="comicvine_local", priority=90, enabled=True))
        elif change == "parent":
            (await session.scalar(select(SeriesExternalIdentity))).revision += 1
        elif change == "catalog":
            original = ComicVineLocalSource.issue

            async def changed(*args, **kwargs):
                result = await original(*args, **kwargs)
                result.data.description = "Updated after preview"
                return result

            monkeypatch.setattr(ComicVineLocalSource, "issue", changed)
        elif change == "page":
            data["page"] = 2
        else:
            data["preview_token"] = "tampered"
    response = await submit(authenticated_client, data)
    assert "Nothing was saved" in response.text and "Preview again" in response.text
    async with sec_db() as session:
        assert (await session.get(Series, sid)).description is None
        saved = await session.scalar(select(Issue))
        assert saved.page_count is None
        assert saved.description == ("Just edited" if change == "field" else None)
        assert await session.scalar(select(SeriesMetadataBaseline)) is None


async def test_only_a_csrf_protected_interactive_operator_can_apply(
    authenticated_client, unauthenticated_client, sec_api_key, sec_db
):
    sid = await seed(sec_db)
    data = await preview(authenticated_client, sid)
    assert (await authenticated_client.post(APPLY, data=data)).status_code == 403
    assert (
        await unauthenticated_client.post(APPLY, data=data, headers={"X-API-Key": sec_api_key})
    ).status_code in (401, 403)
    async with sec_db() as session:
        assert (await session.get(Series, sid)).description is None


async def test_only_the_reviewed_page_is_saved(authenticated_client, sec_db):
    sid = await seed(sec_db, 26)
    result = await submit(authenticated_client, await preview(authenticated_client, sid, 2))
    assert "Filled 4 missing values" in result.text
    async with sec_db() as session:
        changed = list(
            await session.scalars(select(Issue.issue_number).where(Issue.description.is_not(None)))
        )
        assert changed == [26]


async def test_recheck_under_lock_catches_an_edit_during_catalog_io(
    authenticated_client, sec_db, monkeypatch
):
    sid = await seed(sec_db)
    data = await preview(authenticated_client, sid)
    original = ComicVineLocalSource.issue

    async def edit(*args, **kwargs):
        async with sec_db.begin() as session:
            (await session.scalar(select(Issue))).page_count = 123
        return await original(*args, **kwargs)

    monkeypatch.setattr(ComicVineLocalSource, "issue", edit)
    result = await submit(authenticated_client, data)
    assert "Nothing was saved" in result.text
    async with sec_db() as session:
        assert (await session.get(Series, sid)).description is None
        assert (await session.scalar(select(Issue))).page_count == 123
        assert await session.scalar(select(IssueMetadataBaseline)) is None


@pytest.mark.parametrize(
    ("failure", "classified", "gcd_only"),
    [(False, False, False), (True, False, False), (False, True, False), (False, False, True)],
)
async def test_gcd_credit_and_rating_fill_is_atomic(
    authenticated_client,
    sec_db,
    monkeypatch,
    failure,
    classified,
    gcd_only,
    catalog,  # noqa: F811
):
    sid = await seed(sec_db)
    path = "/catalog/gcd.db"
    async with sec_db.begin() as session:
        issue = await session.scalar(select(Issue))
        issue_id = issue.id
        issue.manual_skip = True
        if classified:
            issue.age_classification = "Teen"
        series = await session.get(Series, sid)
        series.monitored = False
        verified = {**LINK, "identity_namespace": IdentityNamespace.GCD}
        session.add_all(
            [
                SeriesExternalIdentity(series_id=sid, external_id="80", **verified),
                IssueExternalIdentity(issue_id=issue_id, external_id="82", **verified),
                MetadataSourceConfig(
                    source="gcd_local", enabled=True, priority=1, settings={"database_path": path}
                ),
            ]
        )
    monkeypatch.setattr(
        "pullbox.services.gcd_local_activation.active_snapshot",
        AsyncMock(return_value=SimpleNamespace(path=path)),
    )
    monkeypatch.setattr(
        GcdLocalSource,
        "series",
        AsyncMock(return_value=MetadataFetch(status=SourceStatus.NOT_FOUND)),
    )
    monkeypatch.setattr(
        GcdLocalSource,
        "issue",
        AsyncMock(
            return_value=MetadataFetch(
                status=SourceStatus.OK,
                data=ProviderIssueRead(
                    source=MetadataSource.GCD_LOCAL,
                    identity_namespace=IdentityNamespace.GCD,
                    external_id="82",
                    series_external_id="80",
                    issue_number_text="1",
                    content_rating="Mature",
                    credits=(MetadataCredit(name="A. Artist", role="Penciller"),),
                ),
            )
        ),
    )
    data = await preview(
        authenticated_client, sid, **({"catalog": "gcd_local"} if gcd_only else {})
    )
    if failure:
        from pullbox.services import metadata_enrichment

        original = metadata_enrichment.save_metadata_baselines

        async def fail_after_write(session, writes, *, workflow):
            assert workflow == "refresh"
            await original(session, writes, workflow=workflow)
            raise ValueError("Synthetic failure after a flush")

        monkeypatch.setattr(metadata_enrichment, "save_metadata_baselines", fail_after_write)
    result = await submit(authenticated_client, data)
    expected = 2 if gcd_only else 4 if classified else 5
    assert ("Nothing was saved" if failure else f"Filled {expected} missing values") in result.text
    async with sec_db() as session:
        series = await session.get(Series, sid)
        issue = await session.get(Issue, issue_id)
        credits = await read_issue_credits(session, [issue_id])
        assert not series.monitored and issue.manual_skip
        if gcd_only:
            assert not catalog
            assert (
                series.description is None
                and issue.page_count is None
                and issue.description is None
            )
        assert await session.scalar(select(func.count()).select_from(IssueExternalIdentity)) == 2
        snapshot = await load_metadata_baseline(session, MetadataEntityKind.ISSUE, issue_id)
        if failure:
            assert not credits and snapshot is None
            assert (
                series.description is None
                and issue.content_rating is None
                and issue.page_count is None
            )
        else:
            assert (issue.content_rating, issue.age_classification) == (
                (None, "Teen") if classified else ("Mature", "Mature")
            )
            assert credits[issue_id] == (MetadataCredit(name="A. Artist", role="penciller"),)
            assert {
                o.field for o in snapshot.snapshot.origins if o.source == MetadataSource.GCD_LOCAL
            } == ({"credits"} if classified else {"credits", "content_rating"})


@pytest.mark.parametrize(("original", "forged"), [("missing", "managed"), ("managed", "missing")])
async def test_refresh_page_approval_cannot_change_mode(
    authenticated_client, sec_db, original, forged
):
    sid = await seed(sec_db)
    data = await preview(authenticated_client, sid, groups="pages", refresh_mode=original)
    response = await submit(authenticated_client, {**data, "refresh_mode": forged})
    assert "Nothing was saved" in response.text
    async with sec_db() as db:
        assert (await db.scalar(select(Issue))).page_count is None
        assert await db.scalar(select(IssueMetadataBaseline)) is None
