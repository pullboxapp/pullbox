"""A confirmed series link verifies only corroborated existing issues."""

import os
import sys
from datetime import date

import pytest
from sqlalchemy import func, select

from pullbox.core.metadata_identity import ExternalIdentityRef as Ref
from pullbox.core.metadata_identity import IdentityNamespace as Namespace
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueIdentityEvent,
    SeriesExternalIdentity,
)
from pullbox.schemas.metadata_sources import MetadataFetch, MetadataPage, SourceStatus
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from tests.api.test_gcd_local import activate, gcd_dump
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_series_metadata_links import confirmation, preview, url
from tests.api.test_series_metadata_links import link_target as _link_target
from tests.unit.test_metadata_discovery import row
from tests.unit.test_metadata_source_reads import issue_row

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest_plugins = ["conftest_security"]
provider_target = _link_target


async def test_daredevil_gcd_legacy_number_links_the_base_not_a_cover(
    authenticated_client, sec_db, tmp_path
):
    import sqlite3
    from contextlib import closing

    from pullbox.providers.metadata.gcd_local import GcdLocalSource
    from pullbox.providers.metadata.gcd_local_database import validate_candidate

    path = gcd_dump(tmp_path / "legacy.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_issue SET number='1 (688)' WHERE id=10")
        db.execute("UPDATE gcd_issue SET number='1 (688) [Rose Besch Cover]' WHERE id=13")
        db.execute("UPDATE gcd_issue SET number='2 (688)' WHERE id=11")
    assert (await activate(authenticated_client, path)).status_code == 200
    async with sec_db.begin() as session:
        series = Series(title="Daredevil", sort_title="daredevil")
        session.add(series)
        await session.flush()
        session.add(
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace="gcd",
                external_id="2999",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        issue = Issue(
            series_id=series.id, issue_number=1, issue_number_text="1", alternative_number="688"
        )
        session.add(issue)
        await session.flush()
        endpoint = f"/api/v1/issues/{issue.id}/metadata-links"

    async def post(action, data):
        return await authenticated_client.post(
            f"{endpoint}/{action}", json=data, headers=csrf(authenticated_client)
        )

    listing = await post("candidates", {"source": "gcd_local", "page": 1})
    assert listing.status_code == 200, listing.text
    rows = listing.json()["data"]["results"]
    base = next(item for item in rows if item["external_id"] == "10")
    assert base["issue_number_key"] == "1"
    assert base["alternative_number_choice"] == "688"
    assert base["gcd_number"] == "1 (688)"
    assert not any(item["external_id"] == "13" for item in rows)
    for wrong in ("11", "13"):
        result = await post("preview", {"source": "gcd_local", "external_id": wrong})
        assert result.status_code == 409, result.text
    result = await post("preview", {"source": "gcd_local", "external_id": "10"})
    assert result.status_code == 200, result.text
    assert result.json()["candidate"]["issue_number_text"] == "1"
    assert result.json()["current"]["alternative_number"] == "688"
    confirmed = await post("confirm", confirmation(result.json()))
    assert confirmed.status_code == 200, confirmed.text
    async with sec_db() as session:
        assert list(await session.scalars(select(IssueExternalIdentity.external_id))) == ["10"]
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    detail = (await adapter.issue("10")).data
    assert detail.alternate_covers[0].name == "Rose Besch Cover"


def test_alternative_number_supports_but_never_replaces_an_exact_number_and_month():
    from dataclasses import replace

    from pullbox.models.issue import IssueType
    from pullbox.providers.metadata.gcd_api_normalization import issue, series
    from pullbox.providers.metadata.metron_normalization import issue as metron
    from pullbox.services.metadata_series_adoption import SourceSeriesBundle
    from pullbox.services.series_issue_linking import LibraryMember, corroborated_ids
    from tests.unit.test_gcd_api_v2 import issue_row as gcd_row

    parent = series({"id": 50494, "name": "Example"})
    item = issue({**gcd_row(number="1 (688)"), "key_date": "1995-03-01"})
    stored = metron({"id": 12, "series": {"id": 21}, "number": "1", "alt_number": "688"})
    assert stored.alternative_number_choice == "688"
    member = LibraryMember(
        1,
        "1",
        None,
        None,
        date(1995, 3, 1),
        None,
        IssueType.ISSUE,
        alternative_number=stored.alternative_number_choice,
    )

    def match(target, *issues):
        return corroborated_ids([target], SourceSeriesBundle(parent, issues, 1, len(issues)))

    assert match(member, item) == {"765609"}
    assert not match(replace(member, cover=None), item)
    assert not match(replace(member, cover=date(1995, 4, 1)), item)
    assert not match(replace(member, number="2"), item)
    assert not match(member, item, issue(gcd_row(765610, "1 (688)")))
    assert not match(member, issue(gcd_row(number="1 (688) [Rose Besch]")))
    sale = date(1995, 1, 1)
    assert not match(
        replace(member, sale=sale, alternative_number="689"),
        item.model_copy(update={"store_date": sale}),
    )


async def test_only_unique_full_upcs_corroborate_a_verified_series_and_number(
    authenticated_client, provider_target, sec_db, monkeypatch
):
    from pullbox.models.issue_edition import IssueEdition, IssueEditionIdentifier
    from pullbox.providers.metadata.metron_normalization import issue
    from pullbox.schemas.metadata_sources import ProviderIssueRead

    sale = date(2026, 4, 1)
    base = "759606216413"
    async with sec_db.begin() as session:
        for n in range(1, 9):
            item = Issue(
                series_id=provider_target,
                issue_number=n,
                store_date=sale if n in {4, 5, 6, 7, 8} else None,
                comicvine_id=900 if n == 8 else None,
            )
            session.add(item)
            await session.flush()
            edition = IssueEdition(issue_id=item.id, edition_key="library")
            session.add(edition)
            await session.flush()
            suffix = f"00{n}11"
            session.add(
                IssueEditionIdentifier(
                    issue_edition_id=edition.id,
                    scheme="upc",
                    literal=f"{base}+{suffix}",
                    normalized=base,
                    supplement=suffix,
                )
            )

    async def catalog(self, source, external_id, *, page=1):
        items = [
            issue(
                {
                    "id": 100 + n,
                    "series": {"id": int(external_id)},
                    "number": "3A" if n == 3 else str(n),
                    "store_date": sale.isoformat(),
                    "upc": code,
                    "variants": [{"id": 80, "name": "Cover B", "upc": code}] if n == 7 else [],
                    "cv_id": 901 if n == 8 else None,
                }
            )
            for n, code in enumerate(
                [
                    base + "00111",
                    base,
                    base + "00311",
                    base + "00421",
                    base + "00511",
                    base + "00511",
                    base + "00711",
                    base + "00811",
                ],
                1,
            )
        ]
        page = MetadataPage[ProviderIssueRead](results=items, total=8)
        # A cached list excludes full artwork records but must retain barcode ambiguity.
        return MetadataFetch(
            status=SourceStatus.OK, data=type(page).model_validate_json(page.model_dump_json())
        )

    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    candidate = (await preview(authenticated_client, provider_target)).json()
    result = await authenticated_client.post(
        url(provider_target) + "/confirm",
        json=confirmation(candidate),
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 200, result.text
    async with sec_db() as session:
        assert list(await session.scalars(select(IssueExternalIdentity.external_id))) == ["101"]


async def test_gcd_catalog_includes_verified_upcs_without_hiding_shared_variant_codes(tmp_path):
    import sqlite3
    from contextlib import closing

    from pullbox.models.issue import IssueType
    from pullbox.providers.metadata.gcd_local import GcdLocalSource
    from pullbox.providers.metadata.gcd_local_database import validate_candidate
    from pullbox.services.metadata_series_adoption import SourceSeriesBundle
    from pullbox.services.series_issue_linking import LibraryMember, corroborated_ids

    path = gcd_dump(tmp_path / "barcodes.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE gcd_issue ADD COLUMN barcode TEXT;
            ALTER TABLE gcd_issue ADD COLUMN no_barcode INTEGER DEFAULT 0;
            UPDATE gcd_issue SET barcode='759606216413-01311' WHERE id=10;
            UPDATE gcd_issue SET barcode='75960621641301311' WHERE id=13;
            UPDATE gcd_issue SET barcode='75960621641301321' WHERE id=11;
            UPDATE gcd_issue SET barcode='75960621641305011',no_barcode=1 WHERE id=12;
        """)
    source = GcdLocalSource(await validate_candidate(str(path)))
    series = (await source.series("2999")).data
    rows = (await source.issues("2999")).data.results
    library = [
        LibraryMember(
            i, n, None, None, None, None, IssueType.ISSUE, frozenset({"759606216413" + s})
        )
        for i, (n, s) in enumerate([("13A", "01311"), ("13B", "01321"), ("50-X", "05011")])
    ]
    assert corroborated_ids(library, SourceSeriesBundle(series, tuple(rows), 1, 3)) == {"11"}


async def test_confirming_legacy_comicvine_series_checks_existing_issues(
    authenticated_client, sec_db, monkeypatch
):
    async with sec_db.begin() as session:
        series = Series(title="Existing", sort_title="existing", comicvine_id=500)
        session.add(series)
        await session.flush()
        pk = series.id
        session.add_all(
            [
                Issue(series_id=pk, issue_number=1, comicvine_id=701),
                Issue(series_id=pk, issue_number=2, store_date=date(1985, 4, 30)),
            ]
        )

    async def profile(self, source, external_id):
        return MetadataFetch(status=SourceStatus.OK, data=row(source, external_id))

    async def catalog(self, source, external_id, *, page=1):
        entries = [
            issue_row(
                source=source,
                identity_namespace=Namespace.COMICVINE,
                series_external_id=external_id,
                external_id=str(700 + n),
                issue_number_text=str(n),
                issue_number_key=str(n),
                store_date=date(1985, 4, 30),
            )
            for n in (1, 2)
        ]
        return MetadataFetch(status=SourceStatus.OK, data=MetadataPage(results=entries, total=2))

    monkeypatch.setattr(MetadataSourceRegistry, "series", profile)
    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    review = await authenticated_client.post(
        url(pk) + "/preview",
        json={"source": "comicvine_api", "external_id": "500"},
        headers=csrf(authenticated_client),
    )
    assert review.status_code == 200, review.text
    result = await authenticated_client.post(
        url(pk) + "/confirm", json=confirmation(review.json()), headers=csrf(authenticated_client)
    )
    assert result.status_code == 200, result.text
    async with sec_db() as session:
        linked = (
            await session.execute(
                select(Issue.comicvine_id, IssueExternalIdentity.external_id)
                .join(IssueExternalIdentity)
                .order_by(Issue.id)
            )
        ).all()
        assert linked == [(701, "701"), (702, "702")]
    assert result.json()["issue_links"]["linked"] == 2


@pytest.mark.parametrize("background", [False, True])
async def test_local_gcd_link_uses_full_designations_and_distinguishes_printings(
    authenticated_client, sec_db, tmp_path, sec_app, monkeypatch, background
):
    from unittest.mock import AsyncMock

    from pullbox.services import series_provider_sync as sync

    assert (await activate(authenticated_client, gcd_dump(tmp_path / "gcd.db"))).status_code == 200
    async with sec_db.begin() as session:
        series = Series(title="Swamp Thing", sort_title="swamp thing", year_start=1985)
        session.add(series)
        await session.flush()
        pk = series.id
        session.add_all(
            [
                Issue(
                    series_id=pk,
                    issue_number=13,
                    issue_number_text="13A",
                    store_date=date(1985, 4, 30),
                ),
                Issue(
                    series_id=pk,
                    issue_number=13,
                    issue_number_text="13B",
                    release_date=date(1985, 9, 1),
                    title="Second",
                ),
                Issue(series_id=pk, issue_number=50, issue_number_text="50-X", title="Third"),
            ]
        )
    review = await authenticated_client.post(
        url(pk) + "/preview",
        json={"source": "gcd_local", "external_id": "2999"},
        headers=csrf(authenticated_client),
    )
    assert review.status_code == 200, review.text
    headers = csrf(authenticated_client)
    if background:
        queue = sync.SeriesSyncQueue(sec_db, AsyncMock(), AsyncMock(), None)
        monkeypatch.setattr(sec_app.state, "series_sync", queue, raising=False)
        headers["X-Pullbox-Series-Sync"] = "background"
    result = await authenticated_client.post(
        url(pk) + "/confirm", json=confirmation(review.json()), headers=headers
    )
    assert result.status_code == 200, result.text
    if background:
        assert result.json()["sync_queued"]
        await queue.step(pk)
    else:
        assert result.json()["issue_links"]["examples"] == ["50-X"]
    async with sec_db() as session:
        saved = (
            await session.execute(
                select(Issue.issue_number_text, IssueExternalIdentity.external_id)
                .join(IssueExternalIdentity)
                .order_by(Issue.id)
            )
        ).all()
        assert saved == [("13A", "10"), ("13B", "11")], await sync.status(session, pk)


async def test_series_link_matches_only_existing_corroborated_issues_once(
    authenticated_client, provider_target, sec_db, monkeypatch
):
    sale = date(2024, 3, 20)
    async with sec_db.begin() as session:
        series = await session.get(Series, provider_target)
        series.comicvine_id = 500
        session.add(
            SeriesExternalIdentity(
                series_id=provider_target,
                identity_namespace="comicvine",
                external_id="500",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        issues = [
            Issue(
                series_id=provider_target,
                issue_number=i,
                comicvine_id=700 + i,
                title=f"My title {i}",
                status=IssueStatus.OWNED,
                store_date=sale if i != 1 else None,
            )
            for i in range(1, 7)
        ]
        session.add_all(issues)
        await session.flush()
        ids = [i.id for i in issues]
        for i in issues:
            session.add(
                IssueExternalIdentity(
                    issue_id=i.id,
                    identity_namespace="comicvine",
                    external_id=str(i.comicvine_id),
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )

    async def profile(self, source, external_id):
        data = row(source, external_id)
        data.cross_identities = [
            Ref(Namespace.COMICVINE, Kind.SERIES, "500"),
            Ref(Namespace.GCD, Kind.SERIES, "600"),
        ]
        return MetadataFetch(status=SourceStatus.OK, data=data)

    def member(number, *, store=None, cv=None, gcd=None):
        return issue_row(
            external_id=str(100 + int(number.rstrip("A"))),
            issue_number_text=number,
            issue_number_key=number,
            store_date=store,
            title="Do not overwrite",
            cross_identities=[
                Ref(ns, Kind.ISSUE, pk)
                for ns, pk in ((Namespace.COMICVINE, cv), (Namespace.GCD, gcd))
                if pk
            ],
        )

    pages = [
        [member("1", cv="701", gcd="801"), member("2", store=sale), member("3")],
        [
            member("4", store=sale, cv="999"),
            member("5A", store=sale),
            member("6", store=date(2023, 3, 20)),
            member("7", store=sale),
        ],
    ]
    calls = []

    async def catalog(self, source, external_id, *, page=1):
        calls.append((source.value, external_id, page))
        return MetadataFetch(
            status=SourceStatus.OK,
            data=MetadataPage(results=pages[page - 1], total=7, next_page=2 if page == 1 else None),
        )

    async def no_fanout(*args, **kwargs):
        pytest.fail("Series linking must not fetch individual issues")

    monkeypatch.setattr(MetadataSourceRegistry, "series", profile)
    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    monkeypatch.setattr(MetadataSourceRegistry, "issue", no_fanout)
    candidate = (await preview(authenticated_client, provider_target)).json()
    assert calls == []
    for replay in (False, True):
        result = await authenticated_client.post(
            url(provider_target) + "/confirm",
            json=confirmation(candidate),
            headers=csrf(authenticated_client),
        )
        assert result.status_code == 200, result.text
        assert result.json()["replayed"] is replay
        if not replay:
            summary = result.json().get("issue_links")
            assert summary == {
                "linked": 2,
                "unmatched": 4,
                "unavailable": False,
                "examples": ["3", "4", "5", "6"],
            }
    assert calls == [("metron_api", "42", 1), ("metron_api", "42", 2)]
    async with sec_db() as session:
        links = list(
            await session.scalars(
                select(IssueExternalIdentity).where(
                    IssueExternalIdentity.identity_namespace != "comicvine"
                )
            )
        )
        assert {(x.issue_id, x.identity_namespace.value, x.external_id) for x in links} == {
            (ids[0], "metron", "101"),
            (ids[0], "gcd", "801"),
            (ids[1], "metron", "102"),
        }
        assert await session.scalar(select(func.count()).select_from(IssueIdentityEvent)) == 3
        original = list(await session.scalars(select(Issue).order_by(Issue.id)))
        assert [i.id for i in original] == ids
        assert all(
            i.title == f"My title {n}" and i.status == IssueStatus.OWNED
            for n, i in enumerate(original, 1)
        )


@pytest.mark.parametrize("problem", ["timeout", "partial", "wrong_parent"])
async def test_series_link_still_succeeds_without_a_trustworthy_catalog(
    authenticated_client, provider_target, sec_db, monkeypatch, problem
):
    sale = date(2024, 3, 20)
    async with sec_db.begin() as session:
        session.add(Issue(series_id=provider_target, issue_number=1, store_date=sale))

    async def catalog(self, source, external_id, *, page=1):
        if problem == "timeout":
            return MetadataFetch(status=SourceStatus.TIMEOUT)
        member = issue_row(
            issue_number_text="1",
            issue_number_key="1",
            store_date=sale,
            series_external_id="43" if problem == "wrong_parent" else "42",
        )
        return MetadataFetch(
            status=SourceStatus.OK,
            data=MetadataPage(results=[member], total=2 if problem == "partial" else 1),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    candidate = (await preview(authenticated_client, provider_target)).json()
    result = await authenticated_client.post(
        url(provider_target) + "/confirm",
        json=confirmation(candidate),
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 200, result.text
    assert result.json().get("issue_links", {}).get("unavailable") is True
    async with sec_db() as session:
        assert await session.scalar(select(SeriesExternalIdentity.external_id)) == "42"
        assert await session.scalar(select(IssueExternalIdentity)) is None
