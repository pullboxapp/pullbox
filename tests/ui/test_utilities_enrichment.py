"""Read-only, exact-link previews on the Utilities page."""

import asyncio
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select

from pullbox.core.metadata_identity import (
    IdentityEvidenceKind,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.sources import ComicVineLocalSource
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import (
    MetadataDomain,
    MetadataFetch,
    ProviderIssueRead,
    ProviderSeriesRead,
    SourceStatus,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest_plugins = ["conftest_security"]

URL = "/utilities/enrich-metadata"
LINK = dict(
    identity_namespace=IdentityNamespace.COMICVINE,
    verification_state=IdentityVerificationState.VERIFIED,
    evidence_kind=IdentityEvidenceKind.PROVIDER_RESULT,
)
LOCAL = dict(source=MetadataSource.COMICVINE_LOCAL, identity_namespace=IdentityNamespace.COMICVINE)


@pytest.fixture
def catalog(monkeypatch):
    calls = []

    async def series(self, identifier, *, validator=None):
        calls.append(("series", identifier))
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderSeriesRead(
                **LOCAL,
                external_id=identifier,
                title="Replacement title",
                description="Catalog overview",
            ),
        )

    async def issue(self, identifier, *, validator=None):
        calls.append(("issue", identifier))
        if identifier == "106":
            from pullbox.services.metadata_discovery import MetadataSourceError

            raise MetadataSourceError(SourceStatus.UNAVAILABLE)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                **LOCAL,
                external_id=identifier,
                series_external_id="99" if identifier == "103" else "42",
                issue_number_text="6" if identifier == "104" else str(int(identifier) - 100),
                title=f"Catalog title {identifier}",
                description="Catalog summary",
                page_count=37,
                content_rating="Not eligible from Comic Vine",
            ),
        )

    monkeypatch.setattr(ComicVineLocalSource, "series", series)
    monkeypatch.setattr(ComicVineLocalSource, "issue", issue)
    return calls


async def seed(factory, count=1):
    async with factory.begin() as session:
        series = Series(title="Gap Finder", sort_title="Gap Finder", year_start=2010)
        session.add(series)
        await session.flush()
        session.add(SeriesExternalIdentity(series_id=series.id, external_id="42", **LINK))
        for number in range(1, count + 1):
            issue = Issue(series_id=series.id, issue_number=number, issue_number_text=str(number))
            session.add(issue)
            await session.flush()
            claim = IssueExternalIdentity(issue_id=issue.id, external_id=str(number + 100), **LINK)
            session.add(claim)
            if number == 2:
                claim.verification_state = IdentityVerificationState.STALE
            if number == 1:
                issue.title = "Already set"
            if number == 5:
                issue.page_count = 0
                snapshot = MetadataSnapshot(
                    identities=(),
                    entity_kind=MetadataEntityKind.ISSUE,
                    values=MetadataValues(
                        issue_number_text="5", description="Manually cleared", page_count=0
                    ),
                    origins=tuple(
                        FieldOrigin(
                            field=key,
                            domain=MetadataDomain.CORE,
                            observed_at=datetime.now(UTC),
                            user_override=key == "title",
                            provider_managed=key != "title",
                        )
                        for key in (
                            "title",
                            "store_date",
                            "cover_date",
                            "credits",
                            "content_rating",
                        )
                    ),
                )
                session.add(
                    IssueMetadataBaseline(
                        issue_id=issue.id, revision=1, snapshot_json=snapshot.model_dump_json()
                    )
                )
        return series.id


async def test_search_only_reads_the_library_and_requires_a_selection(
    authenticated_client, sec_db, catalog
):
    sid = await seed(sec_db)
    async with sec_db.begin() as session:
        session.add(Series(title="Gap Finder", sort_title="Gap Finder", year_start=2026))
    overview = await authenticated_client.get("/utilities")
    assert f'href="{URL}"' in overview.text
    results = await authenticated_client.get(URL, params={"q": "Gap Finder"})
    assert results.status_code == 200
    assert "2010" in results.text and "2026" in results.text
    assert f"series_id={sid}" in results.text
    assert "No series found" in (await authenticated_client.get(URL, params={"q": "%"})).text
    assert catalog == []


@pytest.mark.parametrize(
    "filters,records,pages,linked,issues",
    [
        ({}, 26, 2, 25, 25),
        ({"groups": "pages"}, 25, 1, 25, 25),
        ({"catalog": "comicvine_local"}, 26, 2, 24, 25),
        ({"catalog": "gcd_local"}, 26, 2, 2, 25),
        ({"groups": "ratings"}, 25, 1, 2, 25),
        ({"owned_only": True}, 2, 1, 2, 2),
        ({"owned_only": True, "catalog": "comicvine_local"}, 2, 1, 1, 2),
    ],
)
async def test_work_estimate_counts_unique_verified_links_without_catalog_reads(
    authenticated_client, sec_db, catalog, monkeypatch, filters, records, pages, linked, issues
):
    sid = await seed(sec_db, 25)
    gcd = {**LINK, "identity_namespace": IdentityNamespace.GCD}
    async with sec_db.begin() as db:
        db.add(
            MetadataSourceConfig(
                source="gcd_local",
                enabled=True,
                priority=1,
                settings={"database_path": "/catalog/gcd.db"},
            )
        )
        db.add(SeriesExternalIdentity(series_id=sid, external_id="500", **gcd))
        first, second = list(await db.scalars(select(Issue).order_by(Issue.id).limit(2)))
        # Both catalogs verify #1. Comic Vine's stale #2 link must not count.
        first.status = second.status = IssueStatus.OWNED
        db.add(IssueExternalIdentity(issue_id=first.id, external_id="501", **gcd))
        db.add(IssueExternalIdentity(issue_id=second.id, external_id="502", **gcd))

    async def forbidden(*args, **kwargs):
        pytest.fail("Estimates must not open or validate a catalog")

    monkeypatch.setattr("pullbox.services.gcd_local_activation.active_snapshot", forbidden)
    monkeypatch.setattr(GcdLocalSource, "series", forbidden)
    monkeypatch.setattr(GcdLocalSource, "issue", forbidden)
    statements = []
    event.listen(
        sec_db.kw["bind"].sync_engine,
        "before_cursor_execute",
        lambda conn, cursor, sql, *args: statements.append(sql),
    )
    response = await authenticated_client.get(URL, params={"q": "Gap Finder", **filters})
    assert response.status_code == 200
    rendered = " ".join(re.sub(r"<[^>]*>", "", response.text).split())
    assert f"Records to check: {records}" in rendered
    assert f"Review pages: {pages}" in rendered
    assert f"Linked issues: {linked} of {issues}" in rendered
    assert not catalog
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements
    )


async def test_work_estimate_requires_matching_verified_parent_and_enabled_catalog(
    authenticated_client, sec_db, catalog
):
    sid = await seed(sec_db)
    async with sec_db.begin() as db:
        issue = await db.scalar(select(Issue))
        db.add(
            IssueExternalIdentity(
                issue_id=issue.id,
                external_id="501",
                **{**LINK, "identity_namespace": IdentityNamespace.GCD},
            )
        )
        db.add(
            MetadataSourceConfig(
                source="gcd_local",
                enabled=True,
                priority=1,
                settings={"database_path": "/catalog/gcd.db"},
            )
        )
        parent = await db.scalar(
            select(SeriesExternalIdentity).where(SeriesExternalIdentity.series_id == sid)
        )
        parent.verification_state = IdentityVerificationState.STALE
    page = await authenticated_client.get(URL, params={"q": "Gap Finder"})
    assert "Linked issues: 0 of 1" in " ".join(re.sub(r"<[^>]*>", "", page.text).split())
    async with sec_db.begin() as db:
        parent = await db.scalar(select(SeriesExternalIdentity))
        parent.verification_state = IdentityVerificationState.VERIFIED
        db.add(MetadataSourceConfig(source="comicvine_local", enabled=False, priority=1))
    page = await authenticated_client.get(URL, params={"q": "Gap Finder"})
    assert "Linked issues: 0 of 1" in " ".join(re.sub(r"<[^>]*>", "", page.text).split())
    assert not catalog


async def test_work_estimate_batches_the_visible_search_results(
    authenticated_client, sec_db, catalog
):
    async with sec_db.begin() as db:
        db.add_all(Series(title=f"Batch {n}", sort_title=f"Batch {n}") for n in range(30))
    statements = []
    event.listen(
        sec_db.kw["bind"].sync_engine,
        "before_cursor_execute",
        lambda conn, cursor, sql, *args: statements.append(sql),
    )
    for page, results in ((1, 25), (2, 5)):
        statements.clear()
        response = await authenticated_client.get(URL, params={"q": "Batch", "page": page})
        assert response.text.count('data-testid="enrichment-work-estimate"') == results
        assert sum("issue_external_identities" in sql for sql in statements) == 1
        assert not catalog


@pytest.mark.parametrize(
    "groups,expected,calls",
    [
        ("pages", 1, [("issue", "101")]),
        ("titles", 2, [("series", "42"), ("issue", "101")]),
        ("titles,pages", 3, [("series", "42"), ("issue", "101")]),
        ("ratings", 0, []),
        ("credits", 0, [("issue", "101")]),
        ("publication", 0, [("series", "42"), ("issue", "101")]),
    ],
)
async def test_field_groups_limit_proposals_and_local_catalog_reads(
    authenticated_client, sec_db, catalog, groups, expected, calls
):
    sid = await seed(sec_db)
    response = await authenticated_client.get(URL, params={"series_id": sid, "groups": groups})
    assert response.status_code == 200
    assert f"{expected} suggested value" in response.text
    assert catalog == calls
    assert ("Catalog overview" in response.text) == ("titles" in groups)
    assert ("Catalog summary" in response.text) == ("titles" in groups)
    assert (">37<" in response.text) == ("pages" in groups)
    assert ('name="preview_token"' in response.text) == bool(expected)


@pytest.mark.parametrize("groups", ["", "pages,unknown", "none", "all,pages"])
async def test_bad_field_groups_never_fall_back_to_all(
    authenticated_client, sec_db, catalog, groups
):
    sid = await seed(sec_db)
    response = await authenticated_client.get(URL, params={"series_id": sid, "groups": groups})
    assert response.status_code == 422
    assert not catalog


async def test_field_groups_page_links_keep_selection(authenticated_client, sec_db, catalog):
    sid = await seed(sec_db, 26)
    response = await authenticated_client.get(
        URL, params={"series_id": sid, "groups": "pages", "q": "Gap"}
    )
    assert "groups=pages" in response.text and "page=2" in response.text
    assert ("series", "42") not in catalog
    assert "Catalog title 107" not in response.text
    assert "Catalog summary" not in response.text


@pytest.mark.parametrize(
    "selection", ["", "metron_api", "comicvine_api", "gcd_api_v2", ["all", "gcd_local"]]
)
async def test_catalog_filter_rejects_invalid_or_online_sources(
    authenticated_client, sec_db, catalog, selection
):
    sid = await seed(sec_db)
    response = await authenticated_client.get(URL, params={"series_id": sid, "catalog": selection})
    assert response.status_code == 422
    assert not catalog


async def test_catalog_filter_only_offers_links_for_selected_catalog(
    authenticated_client, sec_db, catalog, monkeypatch
):
    sid = await seed(sec_db)
    path = "/catalog/gcd.db"
    monkeypatch.setattr(
        "pullbox.services.gcd_local_activation.active_snapshot",
        AsyncMock(return_value=SimpleNamespace(path=path)),
    )
    async with sec_db.begin() as session:
        session.add(
            MetadataSourceConfig(
                source="gcd_local", enabled=True, priority=1, settings={"database_path": path}
            )
        )
    params = {"series_id": sid, "catalog": "gcd_local"}
    page = await authenticated_client.get(URL, params=params)
    assert f'href="/series/{sid}#link-provider=gcd_local"' in page.text
    assert "No verified GCD Local series link" in page.text
    assert "#link-provider=comicvine_local" not in page.text
    assert "0 suggested values" in page.text and not catalog
    async with sec_db.begin() as session:
        config = await session.scalar(
            select(MetadataSourceConfig).where(MetadataSourceConfig.source == "gcd_local")
        )
        config.enabled = False
    disabled = await authenticated_client.get(URL, params=params)
    assert "GCD Local: disabled in Metadata settings" in disabled.text
    assert "Link the series first" not in disabled.text
    assert "#link-provider=" not in disabled.text and not catalog


async def test_owned_only_empty_selection_never_reads_the_series_or_suggests_links(
    authenticated_client, sec_db, catalog
):
    sid = await seed(sec_db, 3)
    client = authenticated_client
    results = await client.get(URL, params={"q": "Gap Finder", "owned_only": True})
    assert "0 of 3 owned" in results.text
    assert "Preview all owned issues" not in results.text
    response = await client.get(URL, params={"series_id": sid, "owned_only": True})
    assert response.status_code == 200
    assert "No owned issues in this series." in response.text
    assert 'name="preview_token"' not in response.text
    assert "Review provider links" not in response.text
    assert not catalog


async def test_owned_only_filters_before_paging_and_keeps_the_scope(
    authenticated_client, sec_db, catalog
):
    sid = await seed(sec_db, 28)
    async with sec_db.begin() as db:
        issues = list(await db.scalars(select(Issue).order_by(Issue.issue_number)))
        issues[0].status = IssueStatus.WANTED
        issues[1].status = IssueStatus.DOWNLOADING
        for issue in issues[2:]:
            issue.status = IssueStatus.OWNED
    params = {"q": "Gap", "series_id": sid, "owned_only": True}
    first = await authenticated_client.get(URL, params=params)
    assert "Catalog title 127" in first.text and "Catalog title 128" not in first.text
    assert "owned_only=true" in first.text and "page=2" in first.text
    assert "Catalog overview" not in first.text
    assert ("issue", "101") not in catalog
    catalog.clear()
    last = await authenticated_client.get(URL, params={**params, "page": 2})
    assert "Catalog title 128" in last.text and "26 of 26" in last.text
    assert catalog == [("issue", "128")]


async def test_owned_only_does_not_turn_a_single_owned_issue_into_a_standalone(
    authenticated_client, sec_db, catalog, monkeypatch
):
    from pullbox.services import metadata_enrichment

    sid = await seed(sec_db, 2)
    async with sec_db.begin() as db:
        (await db.scalar(select(Issue).where(Issue.issue_number == 1))).status = IssueStatus.OWNED
    fetch = AsyncMock(wraps=metadata_enrichment.fetch_metadata_snapshot)
    monkeypatch.setattr(metadata_enrichment, "fetch_metadata_snapshot", fetch)
    response = await authenticated_client.get(URL, params={"series_id": sid, "owned_only": True})
    assert "Catalog summary" in response.text
    assert catalog == [("issue", "101")]
    assert fetch.await_count == 1 and fetch.await_args.kwargs["reviewed_issue_year"] is None


async def test_review_links_for_missing_issue_only_under_verified_local_parent(
    authenticated_client, sec_db, catalog
):
    sid = await seed(sec_db, 2)
    async with sec_db.begin() as db:
        missing = Issue(series_id=sid, issue_number=3, issue_number_text="3")
        db.add(missing)
        await db.flush()
        db.add(
            IssueExternalIdentity(
                issue_id=missing.id,
                external_id="903",
                **{**LINK, "identity_namespace": IdentityNamespace.METRON},
            )
        )
    page = await authenticated_client.get(URL, params={"series_id": sid})
    assert page.status_code == 200
    assert "Review provider links" in page.text
    assert f'href="/issues/{missing.id}#link-provider=comicvine_local"' in page.text
    # #1 is verified, #2 has a stale claim, and no remote lookup is needed for #3.
    assert page.text.count("#link-provider=") == 1
    assert catalog == [("series", "42"), ("issue", "101")]
    async with sec_db.begin() as db:
        assert len((await db.scalars(select(IssueExternalIdentity))).all()) == 3
        db.add(MetadataSourceConfig(source="comicvine_local", enabled=False, priority=1))
    disabled = await authenticated_client.get(URL, params={"series_id": sid})
    assert "Review provider links" not in disabled.text


async def test_unlinked_series_offers_one_series_review_not_guesses_for_issues(
    authenticated_client, sec_db, catalog
):
    async with sec_db.begin() as db:
        series = Series(title="No parent", sort_title="No parent")
        db.add(series)
        await db.flush()
        db.add_all([Issue(series_id=series.id, issue_number=n) for n in (1, 2)])
    page = await authenticated_client.get(URL, params={"series_id": series.id})
    assert f'href="/series/{series.id}#link-provider=comicvine_local"' in page.text
    assert page.text.count("#link-provider=") == 1
    assert 'name="preview_token"' not in page.text
    assert catalog == []


async def test_missing_gcd_link_alongside_eligible_cv_values_preserves_proposals_and_locks(
    authenticated_client, sec_db, catalog, monkeypatch
):
    sid = await seed(sec_db, 5)
    path = "/catalog/gcd.db"
    monkeypatch.setattr(
        "pullbox.services.gcd_local_activation.active_snapshot",
        AsyncMock(return_value=SimpleNamespace(path=path)),
    )
    monkeypatch.setattr(
        GcdLocalSource,
        "series",
        AsyncMock(return_value=MetadataFetch(status=SourceStatus.NOT_FOUND)),
    )

    async def forbidden(*args, **kwargs):
        pytest.fail("An absent link cannot trigger a catalog match")

    monkeypatch.setattr(GcdLocalSource, "issue", forbidden)
    monkeypatch.setattr(GcdLocalSource, "issues", forbidden)
    async with sec_db.begin() as db:
        db.add(
            SeriesExternalIdentity(
                series_id=sid,
                external_id="500",
                **{**LINK, "identity_namespace": IdentityNamespace.GCD},
            )
        )
        db.add(
            MetadataSourceConfig(
                source="gcd_local", enabled=True, priority=1, settings={"database_path": path}
            )
        )
        ids = list(await db.scalars(select(Issue.id).order_by(Issue.issue_number)))
    page = await authenticated_client.get(URL, params={"series_id": sid})
    assert "Catalog summary" in page.text and 'name="preview_token"' in page.text
    assert f'href="/issues/{ids[0]}#link-provider=gcd_local"' in page.text
    assert f'href="/issues/{ids[4]}#link-provider=' not in page.text
    cv_only = await authenticated_client.get(
        URL, params={"series_id": sid, "catalog": "comicvine_local"}
    )
    assert "Catalog summary" in cv_only.text
    assert "#link-provider=gcd_local" not in cv_only.text


async def test_preview_only_proposes_verified_missing_fields_and_does_not_write(
    authenticated_client, sec_db, catalog
):
    sid = await seed(sec_db, 6)
    statements = []
    event.listen(
        sec_db.kw["bind"].sync_engine,
        "before_cursor_execute",
        lambda conn, cursor, sql, *args: statements.append(sql),
    )
    response = await authenticated_client.get(URL, params={"series_id": sid})
    assert response.status_code == 200
    assert sorted(catalog) == [("issue", str(n)) for n in (101, 103, 104, 106)] + [("series", "42")]
    assert "Catalog overview" in response.text and "ComicVine Local" in response.text
    assert response.text.count("Catalog summary") == 1
    assert response.text.count(">37<") == 1
    assert "Replacement title" not in response.text
    assert "Catalog title" not in response.text and "Not eligible" not in response.text
    assert "No verified" in response.text and "Review the provider" in response.text
    assert "unavailable" in response.text
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements
    )


async def test_preview_does_not_infer_ownership_from_a_number_or_legacy_id(
    authenticated_client, sec_db, catalog
):
    async with sec_db.begin() as session:
        series = Series(title="Unlinked", sort_title="Unlinked", comicvine_id=42)
        session.add(series)
        await session.flush()
        issue = Issue(series_id=series.id, issue_number=1, comicvine_id=101)
        session.add(issue)
        await session.flush()
        session.add(IssueExternalIdentity(issue_id=issue.id, external_id="101", **LINK))
    response = await authenticated_client.get(URL, params={"series_id": series.id})
    assert response.status_code == 200 and "No verified" in response.text
    assert (
        "0 suggested values" in response.text
        and 'aria-label="Metadata preview"' not in response.text
    )
    assert catalog == []


async def test_preview_bounds_work_and_handles_missing_series(
    authenticated_client, sec_db, catalog
):
    sid = await seed(sec_db, 26)
    response = await authenticated_client.get(URL, params={"series_id": sid, "page": 2})
    assert response.status_code == 200 and "Catalog title 126" in response.text
    assert ("issue", "101") not in catalog
    async with sec_db() as db:
        iid = await db.scalar(select(Issue.id).where(Issue.issue_number == 26))
    assert f'href="/series/{sid}"' in response.text and f'href="/issues/{iid}"' in response.text
    assert 'aria-label="Open Series (opens in a new tab)"' in response.text
    issues = await authenticated_client.get(
        URL, params={"series_id": sid, "page": 2, "groups": "pages"}
    )
    assert f'href="/issues/{iid}"' in issues.text and f'href="/series/{sid}"' not in issues.text
    assert (await authenticated_client.get(URL, params={"series_id": sid + 1})).status_code == 404


async def test_preview_leaves_a_catalog_slot_free_for_browsing(
    authenticated_client, sec_db, catalog, monkeypatch
):
    sid = await seed(sec_db, 9)
    active = peak = 0
    original = ComicVineLocalSource.issue

    async def read(self, *args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            return await original(self, *args, **kwargs)
        finally:
            active -= 1

    monkeypatch.setattr(ComicVineLocalSource, "issue", read)
    response = await authenticated_client.get(URL, params={"series_id": sid})
    assert "Catalog title 109" in response.text
    assert peak == 1


@pytest.mark.parametrize(
    "enabled,priority,winner,selection",
    [
        (True, 1, "GCD description", None),
        (True, 100, "Catalog overview", None),
        (False, 1, "Catalog overview", None),
        (True, 100, "GCD description", "gcd_local"),
        (True, 1, "Catalog overview", "comicvine_local"),
        (False, 1, None, "gcd_local"),
    ],
)
async def test_series_without_issues_uses_enabled_core_priority_only(
    authenticated_client, sec_db, catalog, monkeypatch, enabled, priority, winner, selection
):
    async def forbidden(*args, **kwargs):
        pytest.fail("Preview must not load API credentials")

    monkeypatch.setattr("pullbox.services.metadata_sources.get_comicvine_api_key", forbidden)
    path = "/catalog/gcd.db"
    monkeypatch.setattr(
        "pullbox.services.gcd_local_activation.active_snapshot",
        AsyncMock(return_value=SimpleNamespace(path=path)),
    )
    read = AsyncMock(
        return_value=MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderSeriesRead(
                source=MetadataSource.GCD_LOCAL,
                identity_namespace=IdentityNamespace.GCD,
                external_id="500",
                title="Other title",
                description="GCD description",
            ),
        )
    )
    monkeypatch.setattr(GcdLocalSource, "series", read)
    sid = await seed(sec_db, 0)
    async with sec_db.begin() as session:
        session.add(
            SeriesExternalIdentity(
                series_id=sid,
                external_id="500",
                **{**LINK, "identity_namespace": IdentityNamespace.GCD},
            )
        )
        session.add(
            MetadataSourceConfig(
                source="gcd_local",
                enabled=enabled,
                priority=100,
                domain_priorities={"core": priority},
                settings={"database_path": path},
            )
        )
    params = {"series_id": sid}
    if selection:
        params["catalog"] = selection
    response = await authenticated_client.get(URL, params=params)
    assert response.status_code == 200
    assert read.await_count == int(enabled and selection != "comicvine_local")
    if selection == "gcd_local":
        assert not catalog
    if winner is None:
        assert "disabled in Metadata settings" in response.text
        assert "0 suggested values" in response.text
        return
    assert "no library issues" in response.text and "1 suggested value" in response.text
    assert winner in response.text
    assert ("GCD description" in response.text) != ("Catalog overview" in response.text)


async def test_suggestions_precede_skipped_records_and_empty_results_explain_why(
    authenticated_client, sec_db, catalog
):
    sid = await seed(sec_db, 8)
    response = await authenticated_client.get(URL, params={"series_id": sid})
    assert response.text.index("Catalog title 108") < response.text.index("No verified")
    async with sec_db.begin() as session:
        session.add(MetadataSourceConfig(source="comicvine_local", enabled=False, priority=1))
    catalog.clear()
    response = await authenticated_client.get(URL, params={"series_id": sid})
    assert "0 suggested values" in response.text
    assert "disabled in Metadata settings" in response.text
    assert 'aria-label="Metadata preview"' not in response.text
    assert catalog == []
