"""An unnumbered standalone GCD publication is not a general alias for issue #1."""

import os
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select

from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus, IssueType
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.provider_cache import MetadataProviderCacheEntry
from pullbox.models.publisher import Publisher
from pullbox.models.series import SeriesType
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_series_refresh import (
    SeriesRefreshError,
    refresh_series_catalog_from_sources,
)
from pullbox.services.metadata_sources import load_source_runtime
from tests.api.test_gcd_local import activate, gcd_dump
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_series_metadata_links import confirmation

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest_plugins = ["conftest_security"]


@pytest.fixture
async def archival_quality(authenticated_client, sec_db, tmp_path, request):
    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE gcd_series ADD COLUMN is_singleton INTEGER;
            INSERT INTO gcd_series VALUES
                (122854,'Archival Quality','Archival Quality',2018,2018,1,1,1,0,0,1,'',1);
            INSERT INTO gcd_issue VALUES
                (1791723,122854,'[nn]','',1,0,NULL,'','2018-03-14','2018-03-14',286);
            ALTER TABLE gcd_issue ADD COLUMN on_sale_date_uncertain INTEGER DEFAULT 0;
        """)
        if getattr(request, "param", None) == "uncertain":
            db.execute("UPDATE gcd_issue SET on_sale_date_uncertain=1 WHERE id=1791723")
    assert (await activate(authenticated_client, path)).status_code == 200
    async with sec_db.begin() as session:
        series = Series(
            title="Archival Quality",
            sort_title="archival quality",
            year_start=2018,
            series_type=SeriesType.GRAPHIC_NOVEL,
            issue_count=1,
        )
        session.add(series)
        await session.flush()
        issue = Issue(
            series_id=series.id,
            issue_number=1,
            issue_number_text="1",
            issue_type=IssueType.GN,
            store_date=date(2018, 3, 14),
            release_date=date(2018, 3, 31),
        )
        session.add(issue)
        await session.flush()
        return series.id, issue.id


async def _link_series(client, series_id, external_id):
    base = f"/api/v1/series/{series_id}/metadata-links"
    preview = await client.post(
        base + "/preview",
        json={"source": "gcd_local", "external_id": external_id},
        headers=csrf(client),
    )
    assert preview.status_code == 200, preview.text
    result = await client.post(
        base + "/confirm", json=confirmation(preview.json()), headers=csrf(client)
    )
    assert result.status_code == 200, result.text
    return result.json()["issue_links"]


async def test_standalone_issue_links_on_series_confirmation(
    authenticated_client, sec_db, archival_quality
):
    series_id, issue_id = archival_quality
    summary = await _link_series(authenticated_client, series_id, "122854")
    assert summary["linked"] == 1 and not summary["unmatched"]
    async with sec_db() as session:
        link = (await session.scalars(select(IssueExternalIdentity))).one()
        assert (link.issue_id, link.external_id, link.verification_state) == (
            issue_id,
            "1791723",
            "verified",
        )
        assert (await session.get(Issue, issue_id)).issue_number_text == "1"


@pytest.mark.parametrize("api", [False, True])
async def test_standalone_refresh_links_existing_graphic_novel(
    authenticated_client, sec_app, sec_db, monkeypatch, archival_quality, api
):
    series_id, issue_id = archival_quality
    if api:
        await _stub_api(
            authenticated_client,
            sec_app,
            monkeypatch,
            1791723,
            122854,
            "2018-03-14",
            catalog=True,
            year=2018,
        )
    async with sec_db.begin() as session:
        session.add_all(
            [
                SeriesExternalIdentity(
                    series_id=series_id,
                    identity_namespace="gcd",
                    external_id="122854",
                    verification_state="verified",
                    evidence_kind="user_selection",
                ),
                SeriesExternalIdentity(
                    series_id=series_id,
                    identity_namespace="comicvine",
                    external_id="109078",
                    verification_state="verified",
                    evidence_kind="user_selection",
                ),
                IssueExternalIdentity(
                    issue_id=issue_id,
                    identity_namespace="comicvine",
                    external_id="662163",
                    verification_state="verified",
                    evidence_kind="user_selection",
                ),
            ]
        )
        (await session.get(Series, series_id)).comicvine_id = 109078
        (await session.get(Issue, issue_id)).comicvine_id = 662163
    async with sec_db() as session:
        registry = MetadataSourceRegistry(
            await load_source_runtime(session, gcd_api_enabled=api), gcd_api_enabled=api
        )
        result = await refresh_series_catalog_from_sources(
            session, series_id, registry=registry, defer_unverified=True
        )
        assert not result.created_issue_ids
        await session.commit()
    async with sec_db() as session:
        issue = (await session.scalars(select(Issue))).one()
        assert (issue.id, issue.issue_number_text, issue.page_count) == (
            issue_id,
            "1",
            36 if api else 286,
        )
        assert {
            row.external_id
            for row in await session.scalars(select(IssueExternalIdentity))
            if row.issue_id == issue_id and row.verification_state == "verified"
        } == {"662163", "1791723"}
    links = await authenticated_client.get(f"/api/v1/issues/{issue_id}/metadata-links")
    origins = {row["field"]: row["source"] for row in links.json()["origins"]}
    assert origins["page_count"] == ("gcd_api_v2" if api else "gcd_local")
    assert origins.get("issue_number_text") is None


async def test_standalone_refresh_respects_issue_unlink(
    authenticated_client, sec_db, archival_quality
):
    from tests.api.test_issue_unlink import unlink

    series_id, issue_id = archival_quality
    client = authenticated_client
    assert (await _link_series(client, series_id, "122854"))["linked"] == 1
    params = {"namespace": "gcd", "external_id": "1791723"}
    preview = await unlink(client, issue_id, **params)
    assert preview.status_code == 200, preview.text
    result = await unlink(client, issue_id, preview.json()["review_key"], **params)
    assert result.status_code == 200, result.text
    async with sec_db() as session:
        with pytest.raises(SeriesRefreshError, match="Link provider"):
            await refresh_series_catalog_from_sources(session, series_id, defer_unverified=True)
        await session.commit()
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None
        assert (await session.get(Issue, issue_id)).issue_number_text == "1"


@pytest.mark.parametrize(
    "archival_quality,problem",
    [
        (None, "date"),
        (None, "missing"),
        (None, "year"),
        ("uncertain", "uncertain"),
        (None, "another_issue"),
        (None, "wrong_id"),
    ],
    indirect=["archival_quality"],
)
async def test_standalone_series_link_leaves_unproven_issue_for_review(
    authenticated_client, sec_db, archival_quality, problem
):
    series_id, issue_id = archival_quality
    async with sec_db.begin() as session:
        issue = await session.get(Issue, issue_id)
        if problem == "date":
            issue.store_date = date(2018, 3, 15)
        elif problem == "missing":
            issue.store_date = None
        elif problem == "year":
            (await session.get(Series, series_id)).year_start = 2017
        elif problem == "another_issue":
            session.add(Issue(series_id=series_id, issue_number=2, issue_number_text="2"))
        elif problem == "wrong_id":
            session.add(
                IssueExternalIdentity(
                    issue_id=issue_id,
                    identity_namespace="gcd",
                    external_id="1791724",
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
    summary = await _link_series(authenticated_client, series_id, "122854")
    assert not summary["linked"]
    async with sec_db() as session:
        assert (await session.scalar(select(SeriesExternalIdentity))).external_id == "122854"
        assert list(await session.scalars(select(IssueExternalIdentity.external_id))) == (
            ["1791724"] if problem == "wrong_id" else []
        )


@pytest.fixture
def local_binding():
    return "Trade Paperback"


@pytest.fixture
def local_sale():
    return ""


@pytest.fixture
async def sentient(authenticated_client, sec_db, tmp_path, request, local_binding, local_sale):
    path = gcd_dump(tmp_path / "gcd.db")
    case = getattr(request, "param", None)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE gcd_series ADD COLUMN is_singleton INTEGER;
            ALTER TABLE gcd_series ADD COLUMN binding TEXT;
            INSERT INTO gcd_publisher VALUES (2,'TKO Studios',0);
            INSERT INTO gcd_series VALUES
                (161786,'Sentient','Sentient',2019,2019,2,1,1,0,0,1,'',1,NULL);
            INSERT INTO gcd_issue VALUES
                (2125699,161786,'[nn]','',1,0,NULL,'','2019-00-00','',180);
            ALTER TABLE gcd_issue ADD COLUMN on_sale_date_uncertain INTEGER DEFAULT 0;
            ALTER TABLE gcd_issue ADD COLUMN isbn TEXT;
            UPDATE gcd_issue SET isbn='978-1-7327485-4-5' WHERE id=2125699;
        """)
        db.execute("UPDATE gcd_series SET binding=? WHERE id=161786", (local_binding,))
        db.execute("UPDATE gcd_issue SET on_sale_date=? WHERE id=2125699", (local_sale,))
        if case == "uncertain_sale":
            db.execute("UPDATE gcd_issue SET on_sale_date_uncertain=1 WHERE id=2125699")
        if case == "printing":
            db.execute("""INSERT INTO gcd_issue (id,series_id,number,deleted,variant_of_id)
                          VALUES (2125700,161786,'[nn]',0,2125699)""")
        if case == "not_standalone":
            db.execute("UPDATE gcd_series SET is_singleton=0 WHERE id=161786")
        if case in {"different_date", "library_missing"}:
            db.execute("UPDATE gcd_issue SET on_sale_date='2019-11-13' WHERE id=2125699")
        if case == "uncertain_pages":
            db.execute("ALTER TABLE gcd_issue ADD COLUMN page_count_uncertain INTEGER DEFAULT 1")
    assert (await activate(authenticated_client, path)).status_code == 200
    async with sec_db.begin() as session:
        series = Series(
            title="Sentient II" if case == "title" else "Sentient",
            sort_title="sentient",
            year_start=2018 if case == "year" else 2019,
            publisher=Publisher(name="Other" if case == "publisher" else "TKO Studios"),
            series_type=SeriesType.TPB,
            issue_count=1,
        )
        session.add(series)
        await session.flush()
        issue = Issue(
            series_id=series.id,
            issue_number=1,
            issue_number_text="1",
            issue_type=IssueType.HC if case == "binding" else IssueType.TPB,
            store_date=None if case in {"library_missing", "both_missing"} else date(2019, 11, 12),
            release_date=date(2019, 11, 13),
        )
        session.add(issue)
        await session.flush()
        return series.id, issue.id


@pytest.mark.parametrize("sentient", [None, "library_missing", "both_missing"], indirect=True)
async def test_undated_edition_links_on_confirmation(authenticated_client, sec_db, sentient):
    series_id, issue_id = sentient
    summary = await _link_series(authenticated_client, series_id, "161786")
    assert summary["linked"] == 1 and not summary["unmatched"]
    async with sec_db() as session:
        link = (await session.scalars(select(IssueExternalIdentity))).one()
        assert (link.issue_id, link.external_id, link.verification_state) == (
            issue_id,
            "2125699",
            "verified",
        )


async def _sentient_refresh(sec_db, series_id, api):
    async with sec_db.begin() as session:
        session.add(
            SeriesExternalIdentity(
                series_id=series_id,
                identity_namespace="gcd",
                external_id="161786",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
    async with sec_db() as session:
        registry = MetadataSourceRegistry(
            await load_source_runtime(session, gcd_api_enabled=api), gcd_api_enabled=api
        )
        result = await refresh_series_catalog_from_sources(
            session, series_id, registry=registry, defer_unverified=True
        )
        assert not result.created_issue_ids
        await session.commit()


@pytest.mark.parametrize(
    "publisher,alias",
    [
        ("DC", "DC Comics"),
        ("Vault", "Vault Comics"),
        ("AfterShock", "Aftershock Comics"),
        ("Valiant Entertainment", "DMG/Valiant Entertainment"),
    ],
)
def test_only_reviewed_publisher_aliases_match(publisher, alias):
    from pullbox.services.gcd_unnumbered import _publisher

    assert _publisher(publisher) == _publisher(alias)
    assert _publisher("Another") != _publisher("Another Comics")
    assert _publisher("DMG") != _publisher("Valiant Entertainment")


def test_numbered_special_requires_complete_unique_evidence():
    from dataclasses import replace

    from pullbox.providers.metadata.gcd_api_normalization import issue, series
    from pullbox.services.metadata_series_adoption import SourceSeriesBundle
    from pullbox.services.series_issue_linking import LibraryMember, corroborated_ids
    from tests.unit.test_gcd_api_v2 import issue_row

    code = "76194139302500111"
    base = issue({**issue_row(), "barcode": code})
    member = LibraryMember(
        1, "1", None, None, None, date(2026, 4, 29), IssueType.SPECIAL, codes=frozenset({code})
    )
    parent = series({"id": 50494, "name": "Example", "issue_count": 1})
    bundle = SourceSeriesBundle(parent, (base,), 1, 1, gcd_variant_upcs=())
    assert corroborated_ids([member], bundle) == {base.external_id}
    assert not corroborated_ids([member], replace(bundle, gcd_variant_upcs=None))
    assert not corroborated_ids([member], replace(bundle, gcd_variant_upcs=(code,)))
    assert not corroborated_ids([member], replace(bundle, catalog_total=2))
    for updates in (
        {"store_date": date(2026, 4, 28)},
        {"store_date": date(2026, 4, 30)},
        {"series_external_id": "1"},
        {"issue_number_text": "2"},
        {"gcd_store_date_unverified": True},
    ):
        assert not corroborated_ids(
            [member], replace(bundle, issues=(base.model_copy(update=updates),))
        )


@pytest.mark.parametrize("kind", [IssueType.ANNUAL, IssueType.SPECIAL])
async def test_numbered_singleton_refresh_matches_exact_sale(
    authenticated_client, sec_db, sentient, tmp_path, kind
):
    sid, iid = sentient
    path = tmp_path / "gcd.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_issue SET number='1', on_sale_date='2019-11-12' WHERE id=2125699")
    assert (await activate(authenticated_client, path, revision=1)).status_code == 200
    async with sec_db.begin() as session:
        (await session.get(Issue, iid)).issue_type = kind
        (await session.get(Series, sid)).series_type = SeriesType(kind.value)
    await _sentient_refresh(sec_db, sid, False)
    async with sec_db() as session:
        link = (await session.scalars(select(IssueExternalIdentity))).one()
        assert (link.issue_id, link.external_id) == (iid, "2125699")


@pytest.mark.parametrize(
    "label,eligible",
    [
        ("Ratio 1:10 Incentive Cover - Artist", True),
        ("Second Printing Cover", False),
        ("Cover - Reprint", False),
        ("", False),
    ],
)
async def test_partial_one_shot_requires_same_day_cover_not_reprint(
    authenticated_client, sec_db, sentient, tmp_path, label, eligible
):
    sid, iid = sentient
    path = tmp_path / "gcd.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE gcd_issue ADD COLUMN variant_name TEXT;
            ALTER TABLE gcd_series ADD COLUMN publishing_format TEXT;
            UPDATE gcd_series SET publishing_format='one-shot',binding='saddle-stitched'
                WHERE id=161786;
            UPDATE gcd_publisher SET name='AfterShock' WHERE id=2;
            UPDATE gcd_issue SET on_sale_date='2019-11', isbn=NULL WHERE id=2125699;
        """)
        db.execute(
            """INSERT INTO gcd_issue
            (id,series_id,number,deleted,variant_of_id,variant_name,page_count,on_sale_date)
            VALUES (2125700,161786,'[nn]',0,2125699,?,180,'2019-11-12')""",
            (label,),
        )
    assert (await activate(authenticated_client, path, revision=1)).status_code == 200
    async with sec_db.begin() as session:
        book = await session.get(Series, sid)
        book.series_type = SeriesType.STANDARD
        book.publisher = Publisher(name="Aftershock Comics")
        issue = await session.get(Issue, iid)
        issue.issue_type = IssueType.ISSUE
        issue.page_count = 180
    if eligible:
        await _sentient_refresh(sec_db, sid, False)
        async with sec_db() as session:
            link = (await session.scalars(select(IssueExternalIdentity))).one()
            assert (link.issue_id, link.external_id) == (iid, "2125699")
    else:
        with pytest.raises(SeriesRefreshError):
            await _sentient_refresh(sec_db, sid, False)


@pytest.mark.parametrize("api", [False, True])
async def test_undated_edition_refresh_uses_verified_binding(
    authenticated_client, sec_app, sec_db, monkeypatch, sentient, api
):
    series_id, issue_id = sentient
    if api:
        await _stub_api(
            authenticated_client,
            sec_app,
            monkeypatch,
            2125699,
            161786,
            catalog=True,
            year=2019,
            edition=True,
        )
    await _sentient_refresh(sec_db, series_id, api)
    async with sec_db() as session:
        issue = (await session.scalars(select(Issue))).one()
        assert (issue.id, issue.issue_number_text, issue.store_date, issue.page_count) == (
            issue_id,
            "1",
            date(2019, 11, 12),
            36 if api else 180,
        )
        assert (await session.scalar(select(IssueExternalIdentity))).external_id == "2125699"


@pytest.mark.parametrize(
    "local_sale,api_sale",
    [
        ("2019", None),
        ("2019-11", None),
        ("2019", ""),
        ("2019-11", "2019"),
        ("2019-11-00", "2019-11"),
        ("2019-00-00", "2019-11-00"),
        ("2019-11", "2019-11-12"),
        ("2019-11-12", "2019-11"),
    ],
)
async def test_partial_store_date_preserves_exact_library_day(
    authenticated_client, sec_app, sec_db, monkeypatch, sentient, api_sale
):
    series_id, issue_id = sentient
    if api_sale is not None:
        await _stub_api(
            authenticated_client,
            sec_app,
            monkeypatch,
            2125699,
            161786,
            api_sale,
            catalog=True,
            year=2019,
            edition=True,
        )
    await _sentient_refresh(sec_db, series_id, api_sale is not None)
    async with sec_db() as session:
        link = (await session.scalars(select(IssueExternalIdentity))).one()
        assert (link.issue_id, link.external_id, link.verification_state) == (
            issue_id,
            "2125699",
            "verified",
        )
        issue = (await session.scalars(select(Issue))).one()
        assert (issue.issue_number_text, issue.store_date) == ("1", date(2019, 11, 12))


@pytest.mark.parametrize(
    "sentient,local_sale,api_sale,api_uncertain",
    [
        (None, "2018", None, False),
        (None, "2019-10", None, False),
        (None, "2019-13", None, False),
        (None, "2019-00-12", None, False),
        (None, "2019-11-13", "2019", False),
        (None, "2019-10", "2019-11-12", False),
        (None, "", "2018", False),
        (None, "2019", "2019-10", False),
        (None, "", "2019-02-30", False),
        (None, "2019-11-12", "2019-11-12", True),
        (None, "", "2019-11", True),
        ("uncertain_sale", "2019", "", False),
        ("both_missing", "2019-11", "2019-10", False),
    ],
    indirect=["sentient"],
)
async def test_partial_store_date_requires_review_for_conflicting_or_unverified_dates(
    authenticated_client, sec_app, sec_db, monkeypatch, sentient, api_sale, api_uncertain
):
    if api_sale is not None:
        await _stub_api(
            authenticated_client,
            sec_app,
            monkeypatch,
            2125699,
            161786,
            api_sale,
            catalog=True,
            year=2019,
            edition=True,
            sale_uncertain=api_uncertain,
        )
    with pytest.raises(SeriesRefreshError, match="Store date"):
        await _sentient_refresh(sec_db, sentient[0], api_sale is not None)
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None


@pytest.mark.parametrize("local_sale", ["2019-11"])
@pytest.mark.parametrize(
    "sentient,linked",
    [("both_missing", 1), ("binding", 0), ("printing", 0), ("title", 0)],
    indirect=["sentient"],
)
async def test_partial_store_date_keeps_standalone_checks_on_confirmation(
    authenticated_client, sec_db, sentient, linked
):
    result = await _link_series(authenticated_client, sentient[0], "161786")
    assert result["linked"] == linked
    if linked:
        async with sec_db() as session:
            assert (await session.get(Issue, sentient[1])).store_date is None


@pytest.mark.parametrize("sentient", ["both_missing"], indirect=True)
@pytest.mark.parametrize(
    "local_binding,api_binding,hardcover,linked",
    [
        ("squarebound; trade paperback", None, False, True),
        ("squarebound; trade paperback", "squarebound; trade paperback", False, True),
        ("softcover; trade paperback", "perfect bound (TPB)", False, True),
        ("squarebound; hard cover", "cloth-bound [HC] with dust jacket", True, True),
        ("hardcover with no dust jacket", "hardcover; without dustjacket", True, True),
        ("squarebound", None, False, False),
        ("trade paperback; hardcover", None, False, False),
        ("hardcover (first edition), trade paperback (second edition)", None, True, False),
        ("Trade Paperback", "paperback / hard-cover", False, False),
        ("Trade Paperback", "squarebound; hardcover", False, False),
        ("paperback ?", None, False, False),
        ("not a paperback", None, False, False),
        ("no trade paperback", None, False, False),
        ("paperbackish", None, False, False),
    ],
)
async def test_compound_binding_refresh(
    authenticated_client, sec_app, sec_db, monkeypatch, sentient, api_binding, hardcover, linked
):
    series_id, issue_id = sentient
    if hardcover:
        async with sec_db.begin() as session:
            (await session.get(Series, series_id)).series_type = SeriesType.HARDCOVER
            (await session.get(Issue, issue_id)).issue_type = IssueType.HC
    if api_binding:
        await _stub_api(
            authenticated_client,
            sec_app,
            monkeypatch,
            2125699,
            161786,
            catalog=True,
            year=2019,
            edition=True,
            edition_binding=api_binding,
        )
    if not linked:
        with pytest.raises(SeriesRefreshError, match="binding"):
            await _sentient_refresh(sec_db, series_id, bool(api_binding))
        async with sec_db() as session:
            assert await session.scalar(select(IssueExternalIdentity)) is None
        return
    await _sentient_refresh(sec_db, series_id, bool(api_binding))
    async with sec_db() as session:
        link = (await session.scalars(select(IssueExternalIdentity))).one()
        assert (link.issue_id, link.external_id, link.verification_state) == (
            issue_id,
            "2125699",
            "verified",
        )
        issue = (await session.scalars(select(Issue))).one()
        assert (issue.issue_number_text, issue.store_date) == ("1", None)


async def _graphic_novel(sec_db, sentient, *, files=(), catalog=None, binding=None):
    series_id, issue_id = sentient
    async with sec_db.begin() as session:
        series = await session.get(Series, series_id)
        series.series_type = SeriesType.GRAPHIC_NOVEL
        series.binding = binding
        issue = await session.get(Issue, issue_id)
        issue.issue_type = IssueType.GN
        issue.page_count = catalog
        root = LibraryRoot(name="Library", path="/books")
        for index, pages in enumerate(files):
            session.add(
                LibraryFile(
                    library_root=root,
                    issue_id=issue_id,
                    file_path=f"/books/book-{index}.cbz",
                    file_name=f"book-{index}.cbz",
                    file_size=1234,
                    file_format=FileFormat.CBZ,
                    file_modified_at=datetime.now(UTC),
                    page_count=pages,
                )
            )


@pytest.mark.parametrize(
    "origin",
    [
        {"embedded_documents": ["ComicInfo.xml"]},
        {"copied_from": "MetronInfo.xml", "user_override": True},
    ],
)
async def test_graphic_novel_legacy_xml_count_cannot_confirm_or_dispute_an_edition(
    authenticated_client, sec_db, sentient, origin
):
    from pullbox.models.metadata_baseline import IssueMetadataBaseline
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot
    from pullbox.schemas.series_metadata_links import EditionFacts
    from pullbox.services.gcd_unnumbered import compare_edition

    await _graphic_novel(sec_db, sentient, catalog=180)
    baseline = MetadataSnapshot.model_validate(
        {
            "entity_kind": "issue",
            "identities": [],
            "values": {"page_count": 180},
            "origins": [
                {
                    "field": "page_count",
                    "domain": "core",
                    "observed_at": datetime.now(UTC),
                    **origin,
                }
            ],
        }
    )
    async with sec_db.begin() as session:
        session.add(
            IssueMetadataBaseline(
                issue_id=sentient[1], revision=1, snapshot_json=baseline.model_dump_json()
            )
        )
    assert (await _link_series(authenticated_client, sentient[0], "161786"))["linked"] == 0
    async with sec_db() as session:
        assert (await session.get(Issue, sentient[1])).page_count == 180
        comparison = await compare_edition(
            session,
            sentient[0],
            EditionFacts(year=2019, format_label=None, store_date=None, page_count=176),
        )
        assert comparison.library.page_count is None and not comparison.warning


@pytest.mark.parametrize("api", [False, True])
async def test_graphic_novel_refresh_uses_only_catalog_pages_when_binding_unknown(
    authenticated_client, sec_app, sec_db, monkeypatch, sentient, api
):
    await _graphic_novel(sec_db, sentient, files=(151,), catalog=180)
    if api:
        await _stub_api(
            authenticated_client,
            sec_app,
            monkeypatch,
            2125699,
            161786,
            catalog=True,
            year=2019,
            edition=True,
            edition_pages="180.000",
        )
    await _sentient_refresh(sec_db, sentient[0], api)
    async with sec_db() as session:
        link = (await session.scalars(select(IssueExternalIdentity))).one()
        assert (link.issue_id, link.external_id, link.verification_state) == (
            sentient[1],
            "2125699",
            "verified",
        )
        issue = (await session.scalars(select(Issue))).one()
        assert (issue.issue_number_text, issue.store_date) == ("1", date(2019, 11, 12))


@pytest.mark.parametrize(
    "sentient,files,catalog,binding,linked",
    [
        (None, (), 180, None, 1),
        (None, (), None, None, 0),
        (None, (170,), None, None, 0),
        (None, (180, 170), None, None, 0),
        (None, (None, 180, 190), None, None, 0),
        (None, (180,), 170, None, 0),
        (None, (170,), 180, None, 1),
        (None, (180,), None, None, 0),
        (None, (180,), None, "Hardcover", 0),
        ("printing", (180,), None, None, 0),
        ("uncertain_pages", (180,), None, None, 0),
    ],
    indirect=["sentient"],
)
async def test_graphic_novel_confirmation_requires_consistent_edition_evidence(
    authenticated_client, sec_db, sentient, files, catalog, binding, linked
):
    await _graphic_novel(sec_db, sentient, files=files, catalog=catalog, binding=binding)
    assert (await _link_series(authenticated_client, sentient[0], "161786"))["linked"] == linked


@pytest.mark.parametrize(
    "sentient,api_pages",
    [(None, "170.000"), (None, "180.500"), ("uncertain_pages", "180.000")],
    indirect=["sentient"],
)
async def test_graphic_novel_requires_both_gcd_counts_to_be_exact(
    authenticated_client, sec_app, sec_db, monkeypatch, sentient, api_pages
):
    await _graphic_novel(sec_db, sentient, files=(180,))
    await _stub_api(
        authenticated_client,
        sec_app,
        monkeypatch,
        2125699,
        161786,
        catalog=True,
        year=2019,
        edition=True,
        edition_pages=api_pages,
    )
    with pytest.raises(SeriesRefreshError, match="page count"):
        await _sentient_refresh(sec_db, sentient[0], True)
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None


async def test_graphic_novel_pages_do_not_override_multi_issue_series(sec_db, sentient):
    await _graphic_novel(sec_db, sentient, files=(180,))
    async with sec_db.begin() as session:
        series = await session.get(Series, sentient[0])
        series.issue_count = 2
    with pytest.raises(SeriesRefreshError, match="standalone"):
        await _sentient_refresh(sec_db, sentient[0], False)


@pytest.mark.parametrize("sentient", ["different_date"], indirect=True)
async def test_undated_edition_api_does_not_hide_a_local_date_conflict(
    authenticated_client, sec_app, sec_db, monkeypatch, sentient
):
    await _stub_api(
        authenticated_client,
        sec_app,
        monkeypatch,
        2125699,
        161786,
        catalog=True,
        year=2019,
        edition=True,
    )
    with pytest.raises(
        SeriesRefreshError, match=r"GCD API supplied no Store date.*GCD Local.*2019-11-13"
    ):
        await _sentient_refresh(sec_db, sentient[0], True)
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None


@pytest.mark.parametrize(
    "field,value,linked",
    [
        ("isbn", "9781732748545", 1),
        ("isbn", "0-306-40615-2", 0),
        ("edition_format", "squarebound; trade paperback", 1),
        ("edition_format", "hardcover; trade paperback", 0),
    ],
)
async def test_undated_edition_respects_saved_edition_fields(
    authenticated_client, sentient, field, value, linked
):
    client = authenticated_client
    series_id, issue_id = sentient
    url = f"/api/v1/issues/{issue_id}/metadata-editor/library"
    revision = (await client.get(url)).json()["revision"]
    edited = await client.patch(
        url,
        json={
            "library_revision": revision,
            "edits": {field: {"source": "custom", "value": value, "protect": True}},
        },
        headers=csrf(client),
    )
    assert edited.status_code == 200, edited.text
    assert (await _link_series(client, series_id, "161786"))["linked"] == linked


@pytest.mark.parametrize(
    "sentient,reason",
    [
        ("title", "title"),
        ("publisher", "publisher"),
        ("binding", "binding"),
        ("year", "year"),
        ("printing", "printing"),
        ("not_standalone", "standalone"),
        ("different_date", "2019-11-13"),
    ],
    indirect=["sentient"],
)
async def test_undated_edition_reports_what_prevented_linking(sec_db, sentient, reason):
    with pytest.raises(SeriesRefreshError) as error:
        await _sentient_refresh(sec_db, sentient[0], False)
    message = str(error.value)
    assert reason in message.lower() and "Store date" in message
    if reason != "2019-11-13":
        assert "Link provider" in message
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None


@pytest.fixture
async def omnibus(authenticated_client, sec_db, tmp_path, request):
    """One issue, two printings and a series start before the actual release."""
    path = gcd_dump(tmp_path / "gcd.db")
    case = getattr(request, "param", None)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE gcd_series ADD COLUMN is_singleton INTEGER;
            ALTER TABLE gcd_series ADD COLUMN publishing_format TEXT;
            INSERT INTO gcd_series VALUES
                (209077,'Dark Nights: Death Metal Omnibus','Dark Nights',2024,2024,1,1,1,0,0,1,'',1,
                 'collected edition');
            INSERT INTO gcd_issue VALUES
                (2610396,209077,'[nn]','',1,0,NULL,'','2024-04-00','2024-02-20',992),
                (2610895,209077,'[nn]','',2,0,2610396,'','2024-04-00','2024-02-20',992);
        """)
        if case != "old_dump":
            db.execute("ALTER TABLE gcd_issue ADD COLUMN on_sale_date_uncertain INTEGER DEFAULT 0")
        if case == "uncertain":
            db.execute("UPDATE gcd_issue SET on_sale_date_uncertain=1")
        if case == "different_year":
            db.execute("UPDATE gcd_series SET year_began=2025 WHERE id=209077")
        if case == "second_issue":
            db.execute("UPDATE gcd_issue SET variant_of_id=NULL WHERE id=2610895")
        if case == "not_singleton":
            db.execute("UPDATE gcd_series SET is_singleton=0 WHERE id=209077")
        if case == "ongoing":
            db.execute("UPDATE gcd_series SET is_current=1 WHERE id=209077")
    assert (await activate(authenticated_client, path)).status_code == 200
    async with sec_db.begin() as session:
        series = Series(
            title="Dark Nights: Death Metal Omnibus",
            sort_title="dark nights",
            year_start=2023,
            year_end=2024,
            series_type=SeriesType.OMNIBUS,
        )
        session.add(series)
        await session.flush()
        session.add(
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace="gcd",
                external_id="209077",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        issue = Issue(
            series_id=series.id,
            issue_number=1,
            issue_number_text="1",
            issue_type=IssueType.HC,
            release_date=date(2024, 2, 1),
            store_date=date(2024, 2, 20),
        )
        session.add(issue)
        await session.flush()
        return issue.id


async def _preview_omnibus(client, issue, source="gcd_local", identifier="2610396"):
    return await client.post(
        f"/api/v1/issues/{issue}/metadata-links/preview",
        json={"source": source, "external_id": identifier},
        headers=csrf(client),
    )


@pytest.fixture
async def paperback(authenticated_client, sec_db, tmp_path, omnibus):
    client = authenticated_client
    with closing(sqlite3.connect(tmp_path / "gcd.db")) as db, db:
        db.executescript("""
            ALTER TABLE gcd_series ADD COLUMN binding TEXT;
            UPDATE gcd_series SET name='Superman and the Authority', year_began=2022,
                year_ended=2022, binding='trade paperback' WHERE id=209077;
            UPDATE gcd_issue SET page_count=148, on_sale_date='2022-11-22'
                WHERE series_id=209077;
            INSERT INTO gcd_series VALUES
                (178475,'Superman and the Authority','Superman',2021,2021,1,1,1,0,0,1,'',1,
                 'collected edition','hardcover with dustjacket');
            INSERT INTO gcd_issue VALUES
                (2281345,178475,'[nn]','',1,0,NULL,'','2021-11-00','2021-11-30',152,0);
        """)
    assert (await activate(client, tmp_path / "gcd.db", revision=1)).status_code == 200
    async with sec_db.begin() as session:
        issue = await session.get(Issue, omnibus)
        issue.store_date = date(2021, 11, 30)
        issue.page_count = 152
        issue.issue_type = IssueType.TPB
        series_id = issue.series_id
        book = await session.get(Series, series_id)
        book.title = "Superman and the Authority"
        book.series_type = SeriesType.TPB
        book.year_start = 2021
        book.year_end = 2022
        book.issue_count = 1
    return series_id, omnibus


@pytest.fixture
async def conflicting_edition(authenticated_client, sec_db, tmp_path, paperback, request):
    """Same book and binding, another year, with a later printing sharing its ISBN."""
    series_id, issue_id = paperback
    sale = getattr(request, "param", "2022-08")
    with closing(sqlite3.connect(tmp_path / "gcd.db")) as db, db:
        db.executescript("""
            ALTER TABLE gcd_issue ADD COLUMN isbn TEXT;
            ALTER TABLE gcd_issue ADD COLUMN publication_date TEXT;
            UPDATE gcd_issue SET isbn='9781534319998', key_date='2022-08-01',
                publication_date='August 2022'
                WHERE series_id=209077;
            UPDATE gcd_issue SET on_sale_date='2023-03' WHERE id=2610895;
        """)
        db.execute("UPDATE gcd_issue SET on_sale_date=? WHERE id=2610396", (sale,))
        publisher = db.execute("SELECT name FROM gcd_publisher WHERE id=1").fetchone()[0]
    assert (
        await activate(authenticated_client, tmp_path / "gcd.db", revision=2)
    ).status_code == 200
    async with sec_db.begin() as session:
        book = await session.get(Series, series_id)
        book.publisher = Publisher(name=publisher)
        book.year_end = 2021
        issue = await session.get(Issue, issue_id)
        issue.release_date = date(2021, 11, 30)
    return series_id, issue_id


@pytest.mark.parametrize("source", ["gcd_local", "gcd_api_v2"])
@pytest.mark.parametrize("conflicting_edition", ["2022-08", "2022-08-17"], indirect=True)
async def test_manual_edition_review_preserves_dates_through_refresh(
    authenticated_client, sec_app, sec_db, monkeypatch, conflicting_edition, source, tmp_path
):
    client = authenticated_client
    sid, iid = conflicting_edition
    with closing(sqlite3.connect(tmp_path / "gcd.db")) as db:
        sale = db.execute("SELECT on_sale_date FROM gcd_issue WHERE id=2610396").fetchone()[0]
    if source == "gcd_api_v2":
        await _stub_api(client, sec_app, monkeypatch, 2610396, 209077, sale)
    async with sec_db() as session:
        with pytest.raises(SeriesRefreshError) as error:
            await refresh_series_catalog_from_sources(session, sid, defer_unverified=True)
        assert all(part in str(error.value) for part in ("2021", "2022", "2021-11-30", sale))
    preview = await _preview_omnibus(client, iid, source)
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert data["edition_conflict"] and not data.get("edition_support")
    facts = data["edition_comparison"]
    assert facts["library"]["year"] == 2021 and facts["provider"]["year"] == 2022
    assert facts["library"]["store_date"] == "2021-11-30"
    assert (facts["provider"]["store_date"] or facts["provider"]["partial_store_date"]) == sale
    url = f"/api/v1/issues/{iid}/metadata-links/confirm"
    body = confirmation(data)
    implicit = await client.post(url, json=body, headers=csrf(client))
    assert implicit.status_code == 409 and "Confirm GCD edition" in implicit.text
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None
    explicit = await client.post(url, json={**body, "confirm_edition": True}, headers=csrf(client))
    assert explicit.status_code == 200, explicit.text
    assert explicit.json()["filled_fields"] == 0
    async with sec_db() as session:
        assert (await session.scalars(select(IssueExternalIdentity))).one().external_id == "2610396"
        result = await refresh_series_catalog_from_sources(session, sid, replace_managed=True)
        assert not result.notices and not result.created_issue_ids
        await session.commit()
    refreshed = await client.post(f"/api/v1/issues/{iid}/refresh-metadata", headers=csrf(client))
    assert refreshed.status_code == 200, refreshed.text
    async with sec_db() as session:
        book = await session.get(Series, sid)
        issue = await session.get(Issue, iid)
        assert (book.year_start, book.year_end) == (2021, 2021)
        assert issue.release_date == issue.store_date == date(2021, 11, 30)
        assert issue.publication_date is None


@pytest.mark.parametrize("numbered", [True, False])
async def test_conflicting_edition_with_verified_cached_isbn_requires_review(
    authenticated_client, sec_db, conflicting_edition, tmp_path, monkeypatch, numbered
):
    from pullbox.providers.metadata.locg import IssueDetails
    from pullbox.services import locg_cache

    sid, iid = conflicting_edition
    path = tmp_path / "gcd.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_publisher SET name='Valiant Entertainment' WHERE id=1")
        db.execute("UPDATE gcd_issue SET on_sale_date='2021-12-01' WHERE id=2610396")
        if numbered:
            db.execute("UPDATE gcd_issue SET number='1' WHERE series_id=209077")
            db.execute("UPDATE gcd_series SET is_singleton=0,is_current=1 WHERE id=209077")
    assert (await activate(authenticated_client, path, revision=3)).status_code == 200
    async with sec_db.begin() as session:
        book = await session.get(Series, sid)
        book.publisher = Publisher(name="DMG/Valiant Entertainment")
    await _link_publication(sec_db, iid)
    isbn = None

    async def peek(db, parent, requests, now, *, require_binding):
        assert parent == 151302 and require_binding == {"2346682"}
        assert requests["2346682"][0] == "1"
        return {"2346682": (now, IssueDetails(isbn=isbn))}

    monkeypatch.setattr(locg_cache, "peek_details", peek)
    client = authenticated_client
    assert (await _preview_omnibus(client, iid)).status_code == 409
    isbn = "9781534319998"
    preview = await _preview_omnibus(client, iid)
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert data["edition_conflict"] and "one day" in data["edition_comparison"]["warning"]
    url = f"/api/v1/issues/{iid}/metadata-links/confirm"
    body = confirmation(data)
    assert (await client.post(url, json=body, headers=csrf(client))).status_code == 409
    body["confirm_edition"] = True
    isbn = "9781939346513"
    assert (await client.post(url, json=body, headers=csrf(client))).status_code == 409
    isbn = "9781534319998"
    explicit = await client.post(url, json=body, headers=csrf(client))
    assert explicit.status_code == 200, explicit.text
    assert explicit.json()["filled_fields"] == 0
    async with sec_db() as session:
        await refresh_series_catalog_from_sources(session, sid, replace_managed=True)
        await session.commit()
    refresh = await client.post(f"/api/v1/issues/{iid}/refresh-metadata", headers=csrf(client))
    assert refresh.status_code == 200, refresh.text
    async with sec_db() as session:
        assert (await session.get(Issue, iid)).store_date == date(2021, 11, 30)
        assert (await session.get(Series, sid)).year_start == 2021


@pytest.mark.parametrize("change", ["title", "binding", "publisher", "variant", "changed"])
async def test_conflicting_edition_needs_exact_current_proof(
    authenticated_client, sec_db, conflicting_edition, change
):
    sid, iid = conflicting_edition
    client = authenticated_client
    async with sec_db.begin() as session:
        book = await session.get(Series, sid)
        if change == "title":
            book.title = "Another book"
        if change == "publisher":
            book.publisher = Publisher(name="Other")
        if change == "binding":
            (await session.get(Issue, iid)).issue_type = IssueType.HC
    preview = await _preview_omnibus(
        client, iid, identifier="2610895" if change == "variant" else "2610396"
    )
    if change == "changed":
        assert preview.status_code == 200, preview.text
        async with sec_db.begin() as session:
            (await session.get(Issue, iid)).issue_type = IssueType.HC
        preview = await client.post(
            f"/api/v1/issues/{iid}/metadata-links/confirm",
            json={**confirmation(preview.json()), "confirm_edition": True},
            headers=csrf(client),
        )
    assert preview.status_code == 409, preview.text
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None


@pytest.mark.parametrize("api_year", [2022, 2023])
async def test_old_api_catalog_can_explain_year_conflict_only_for_same_edition(
    authenticated_client, sec_db, sec_app, monkeypatch, conflicting_edition, api_year
):
    sid, _ = conflicting_edition
    await _stub_api(
        authenticated_client,
        sec_app,
        monkeypatch,
        2610396,
        209077,
        catalog=True,
        year=api_year,
    )
    async with sec_db() as session:
        registry = MetadataSourceRegistry(
            await load_source_runtime(session, gcd_api_enabled=True), gcd_api_enabled=True
        )
        with pytest.raises(SeriesRefreshError) as error:
            await refresh_series_catalog_from_sources(
                session, sid, registry=registry, defer_unverified=True
            )
        assert "GCD API" in str(error.value)
        assert ("2022-08" in str(error.value)) == (api_year == 2022)
        assert await session.scalar(select(IssueExternalIdentity)) is None


_LEGACY_CATALOG = (
    "The provider issue catalog changed or disagrees with this series. "
    "Review the issue match before retrying."
)


async def _finished_with_notice(sec_db, sid, notice):
    from pullbox.services import series_provider_sync as sync

    async with sec_db.begin() as session:
        await sync.enqueue(session, sid, "test", linked=True, before=None)
        await session.flush()
        row = await sync._row(session, sid)
        work = sync._Work.model_validate(row.payload)
        work.progress.phase = "finished"
        work.notice("Unrelated warning.")
        work.notice(notice)
        sync._save(row, work)


@pytest.mark.parametrize("case", ["date", "same_date", "changed_parent", "no_catalog", "siblings"])
async def test_legacy_catalog_notice_uses_current_verified_edition_only(
    authenticated_client, sec_db, omnibus, tmp_path, case
):
    from pullbox.services import series_provider_sync as sync

    async with sec_db.begin() as session:
        issue = await session.get(Issue, omnibus)
        sid = issue.series_id
        if case != "same_date":
            issue.store_date = date(2024, 2, 21)
    await _finished_with_notice(sec_db, sid, _LEGACY_CATALOG)
    if case == "no_catalog":
        (tmp_path / "gcd.db").unlink()
    async with sec_db.begin() as session:
        if case == "changed_parent":
            (await session.scalar(select(SeriesExternalIdentity))).external_id = "123"
        if case == "siblings":
            session.add(Issue(series_id=sid, issue_number=2, issue_number_text="2"))
    async with sec_db() as session:
        notices = (await sync.status(session, sid)).notices
        assert notices[0] == "Unrelated warning." and len(notices) == 2
        assert _LEGACY_CATALOG not in notices
        if case == "date":
            assert all(
                part in notices[1]
                for part in (
                    "GCD Local",
                    "2610396",
                    "[nn]",
                    "2024-02-21",
                    "2024-02-20",
                    "Link provider",
                )
            )
        else:
            assert "Refresh metadata" in notices[1] and "GCD" not in notices[1]
        assert await session.scalar(select(IssueExternalIdentity)) is None
        assert (await sync._row(session, sid)).payload["progress"]["notices"][1] == _LEGACY_CATALOG


@pytest.mark.parametrize("kind", ["unnumbered", "numbered", "legacy"])
async def test_stale_edition_notice_tracks_the_exact_issue(
    authenticated_client, sec_db, conflicting_edition, kind
):
    from pullbox.services import series_provider_sync as sync

    sid, iid = conflicting_edition
    old = (
        "GCD API lists issue ID 2610396 as unnumbered [nn]. Library #1 has no verified "
        "GCD issue link. Open #1 and choose Link provider to compare the edition and Store "
        "date before confirming."
    )
    if kind == "numbered":
        old = (
            "GCD Local issue ID 2610396. Store date: 2021-11-30 for library #1, "
            "2021-12-01 on GCD. Check the series link and printing. Open #1 and choose "
            "Link provider to review the edition."
        )
    elif kind == "legacy":
        old = _LEGACY_CATALOG
    await _finished_with_notice(sec_db, sid, old)
    async with sec_db.begin() as session:
        status = await sync.status(session, sid)
        assert len(status.notices) == 2
        sale = "2021-12-01" if kind == "numbered" else "2022-08"
        assert all(part in status.notices[1] for part in ("2021-11-30", sale, "2610396"))
        session.add(
            IssueExternalIdentity(
                issue_id=iid,
                identity_namespace="gcd",
                external_id="2610396",
                verification_state="stale",
                evidence_kind="user_selection",
            )
        )
    async with sec_db.begin() as session:
        assert len((await sync.status(session, sid)).notices) == 2
        link = await session.scalar(select(IssueExternalIdentity))
        link.verification_state = "verified"
        link.external_id = "2610895"
    async with sec_db.begin() as session:
        assert len((await sync.status(session, sid)).notices) == 2
        (await session.scalar(select(IssueExternalIdentity))).external_id = "2610396"
    async with sec_db() as session:
        assert (await sync.status(session, sid)).notices == ["Unrelated warning."]
        assert (await sync._row(session, sid)).payload["progress"]["notices"][1] == old


async def _link_publication(sec_db, issue_id, title="Superman and the Authority TP", day=22):
    from pullbox.models import User
    from pullbox.providers.metadata.locg import (
        CatalogIssue,
        CatalogSelection,
        Publication,
        SeriesHit,
    )
    from pullbox.services.locg_series_add import record_edition_identity

    async with sec_db.begin() as session:
        selection = CatalogSelection(
            SeriesHit(id=151302, title="Superman and the Authority"),
            (CatalogIssue(2346682, 1, "1"),),
            "b" * 64,
            Publication(id=2346682, title=title, year=2022, store_date=date(2022, 11, day)),
        )
        await record_edition_identity(
            session,
            await session.get(Issue, issue_id),
            selection,
            await session.scalar(select(User.id)),
        )


@pytest.mark.parametrize("source", ["gcd_local", "gcd_api_v2"])
async def test_corroborated_edition_requires_explicit_link_only_confirmation(
    authenticated_client, sec_db, sec_app, monkeypatch, paperback, source
):
    client = authenticated_client
    series_id, issue_id = paperback
    await _link_publication(sec_db, issue_id)
    if source == "gcd_api_v2":
        await _stub_api(client, sec_app, monkeypatch, 2610396, 209077, "2022-11-22")
    async with sec_db() as session:
        with pytest.raises(SeriesRefreshError, match="Link provider"):
            await refresh_series_catalog_from_sources(session, series_id)
    preview = await _preview_omnibus(client, issue_id, source)
    assert preview.status_code == 200, preview.text
    assert preview.json()["edition_support"] == "LOCG 2346682"
    assert "Store date" in preview.json()["edition_comparison"]["warning"]
    body = confirmation(preview.json())
    url = f"/api/v1/issues/{issue_id}/metadata-links/confirm"
    implicit = await client.post(url, json=body, headers=csrf(client))
    assert implicit.status_code == 409, implicit.text
    assert "Reload the issue page" in implicit.json()["detail"]
    assert "Confirm GCD edition" in implicit.json()["detail"]
    async with sec_db() as session:
        assert (await session.scalars(select(IssueExternalIdentity))).one().external_id == "2346682"
    explicit = await client.post(url, json={**body, "confirm_edition": True}, headers=csrf(client))
    assert explicit.status_code == 200, explicit.text
    assert explicit.json()["filled_fields"] == 0
    async with sec_db() as session:
        assert set(await session.scalars(select(IssueExternalIdentity.external_id))) == {
            "2346682",
            "2610396",
        }
        issue = await session.get(Issue, issue_id)
        assert (issue.store_date, issue.page_count, issue.issue_number_text) == (
            date(2021, 11, 30),
            152,
            "1",
        )
        result = await refresh_series_catalog_from_sources(session, series_id)
        assert not result.notices and not result.created_issue_ids
    refreshed = await client.post(
        f"/api/v1/issues/{issue_id}/refresh-metadata", headers=csrf(client)
    )
    assert refreshed.status_code == 200, refreshed.text


@pytest.mark.parametrize("change", ["unlink", "stale", "changed"])
async def test_corroborating_link_must_still_match_on_confirmation(
    authenticated_client, sec_db, paperback, change
):
    import json

    _, issue_id = paperback
    await _link_publication(sec_db, issue_id)
    client = authenticated_client
    preview = await _preview_omnibus(client, issue_id)
    assert preview.status_code == 200, preview.text
    async with sec_db.begin() as session:
        link = await session.scalar(select(IssueExternalIdentity))
        if change == "unlink":
            await session.delete(link)
        elif change == "stale":
            link.verification_state = "stale"
        else:
            locator = json.loads(link.evidence_locator)
            locator["edition"]["publication"]["store_date"] = "2022-11-23"
            link.evidence_locator = json.dumps(locator)
    result = await client.post(
        f"/api/v1/issues/{issue_id}/metadata-links/confirm",
        json={**confirmation(preview.json()), "confirm_edition": True},
        headers=csrf(client),
    )
    assert result.status_code == 409, result.text
    async with sec_db() as session:
        assert not await session.scalar(
            select(IssueExternalIdentity).where(IssueExternalIdentity.identity_namespace == "gcd")
        )


@pytest.mark.parametrize(
    ("title", "day"),
    [
        ("Other Book TP", 22),
        ("Superman and the Authority HC", 22),
        ("Superman and the Authority TP", 23),
    ],
)
async def test_incomplete_edition_agreement_does_not_unlock_gcd(
    authenticated_client, sec_db, paperback, title, day
):
    _, issue_id = paperback
    await _link_publication(sec_db, issue_id, title, day)
    preview = await _preview_omnibus(authenticated_client, issue_id)
    assert preview.status_code == 409, preview.text


@pytest.mark.parametrize("change", [None, "issue", "parent", "stale", "other_gcd", "no_cross_id"])
async def test_alternate_provider_must_explicitly_identify_the_same_gcd_issue(
    authenticated_client, sec_db, paperback, change
):
    from datetime import UTC, datetime

    from pullbox.core.metadata_identity import (
        ExternalIdentityRef,
        IdentityNamespace,
        MetadataEntityKind,
    )
    from pullbox.schemas.metadata_sources import ProviderIssueRead
    from pullbox.services.editor_observations import issue_bindings, remember

    series_id, issue_id = paperback
    async with sec_db.begin() as db:
        db.add(
            SeriesExternalIdentity(
                series_id=series_id,
                identity_namespace="metron",
                external_id="911",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        link = IssueExternalIdentity(
            issue_id=issue_id,
            identity_namespace="metron",
            external_id="922",
            verification_state="verified",
            evidence_kind="user_selection",
        )
        db.add(link)
        await db.flush()
        row = ProviderIssueRead(
            source="metron_api",
            identity_namespace="metron",
            external_id="923" if change == "issue" else "922",
            series_external_id="912" if change == "parent" else "911",
            issue_number_text="1",
            store_date=date(2022, 11, 22),
            cross_identities=[]
            if change == "no_cross_id"
            else [
                ExternalIdentityRef(
                    IdentityNamespace.GCD,
                    MetadataEntityKind.ISSUE,
                    "2610895" if change == "other_gcd" else "2610396",
                )
            ],
        )
        await remember(db, await issue_bindings(db, issue_id, series_id), row, datetime.now(UTC))
        if change == "stale":
            link.revision += 1
    preview = await _preview_omnibus(authenticated_client, issue_id)
    if change is None:
        assert preview.status_code == 200, preview.text
        assert preview.json()["edition_support"] == "Metron 922"
    else:
        assert preview.status_code == 409, preview.text


async def test_gcd_edition_review_and_refresh_explain_different_printing(
    authenticated_client, sec_db, paperback
):
    client = authenticated_client
    series_id, omnibus = paperback
    async with sec_db() as session:
        with pytest.raises(SeriesRefreshError) as error:
            await refresh_series_catalog_from_sources(session, series_id)
        message = str(error.value)
        assert "2022-11-22" in message and "2021-11-30" in message
        assert "series link" in message and "2610396" in message
        assert "only if the issue IDs match" not in message
    candidates = await client.post(
        f"/api/v1/issues/{omnibus}/metadata-links/candidates",
        json={"source": "gcd_local"},
        headers=csrf(client),
    )
    assert candidates.status_code == 200, candidates.text
    assert "Store date" in candidates.json()["edition_comparison"]["warning"]
    issue_review = await _preview_omnibus(client, omnibus)
    assert issue_review.status_code == 409
    assert "2021-11-30" in issue_review.text and "2022-11-22" in issue_review.text
    async with sec_db.begin() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None
        await session.delete(await session.scalar(select(SeriesExternalIdentity)))
    preview = await client.post(
        f"/api/v1/series/{series_id}/metadata-links/preview",
        json={"source": "gcd_local", "external_id": "209077"},
        headers=csrf(client),
    )
    assert preview.status_code == 200, preview.text
    comparison = preview.json()["edition_comparison"]
    assert comparison["library"]["page_count"] == 152
    assert comparison["library"]["store_date"] == "2021-11-30"
    assert comparison["provider"]["format_label"] == "trade paperback"
    assert comparison["provider"]["page_count"] == 148
    assert comparison["provider"]["store_date"] == "2022-11-22"
    assert "Store date" in comparison["warning"]
    hardcover = await client.post(
        f"/api/v1/series/{series_id}/metadata-links/preview",
        json={"source": "gcd_local", "external_id": "178475"},
        headers=csrf(client),
    )
    assert hardcover.status_code == 200, hardcover.text
    comparison = hardcover.json()["edition_comparison"]
    assert comparison["library"]["store_date"] == comparison["provider"]["store_date"]
    assert comparison["library"]["page_count"] == comparison["provider"]["page_count"]
    assert "format" in comparison["warning"]
    async with sec_db() as session:
        assert await session.scalar(select(SeriesExternalIdentity)) is None


@pytest.mark.parametrize("api", [False, True])
async def test_series_refresh_preserves_verified_unnumbered_issue(
    authenticated_client, sec_app, sec_db, monkeypatch, civil_war, api
):
    client = authenticated_client
    if api:
        await _stub_api(client, sec_app, monkeypatch, 300965, 18798, catalog=True)
    async with sec_db.begin() as session:
        series_id = (await session.get(Issue, civil_war)).series_id
        session.add(
            IssueExternalIdentity(
                issue_id=civil_war,
                identity_namespace="gcd",
                external_id="300965",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
    async with sec_db() as session:
        registry = MetadataSourceRegistry(
            await load_source_runtime(session, gcd_api_enabled=api), gcd_api_enabled=api
        )
        result = await refresh_series_catalog_from_sources(session, series_id, registry=registry)
        assert not result.notices and not result.created_issue_ids
        assert result.series.issue_count == 1
        await session.commit()
    async with sec_db() as session:
        issue = (await session.scalars(select(Issue))).one()
        assert (issue.id, issue.issue_number_text, issue.page_count) == (
            civil_war,
            "1",
            36 if api else 32,
        )
    links = await client.get(f"/api/v1/issues/{civil_war}/metadata-links")
    origins = {row["field"]: row["source"] for row in links.json()["origins"]}
    assert origins["page_count"] == ("gcd_api_v2" if api else "gcd_local")
    assert not origins.get("issue_number_text")


@pytest.mark.parametrize(
    "omnibus,problem,guidance",
    [
        (None, "unlinked", "Link provider"),
        (None, "wrong_id", "Link provider"),
        (None, "stale", "Link provider"),
        (None, "second_issue", "only issue"),
        ("second_issue", "multiple_base_issues", "only issue"),
        (None, "date", "Store date"),
    ],
    indirect=["omnibus"],
)
async def test_series_refresh_rejects_unproven_unnumbered_issue(sec_db, omnibus, problem, guidance):
    async with sec_db.begin() as session:
        issue = await session.get(Issue, omnibus)
        series_id = issue.series_id
        if problem != "unlinked":
            session.add(
                IssueExternalIdentity(
                    issue_id=omnibus,
                    identity_namespace="gcd",
                    external_id="2610895" if problem == "wrong_id" else "2610396",
                    verification_state="stale" if problem == "stale" else "verified",
                    evidence_kind="user_selection",
                )
            )
        if problem == "second_issue":
            session.add(Issue(series_id=series_id, issue_number=2, issue_number_text="2"))
        if problem == "date":
            issue.store_date = date(2024, 2, 21)
    async with sec_db() as session:
        with pytest.raises(SeriesRefreshError) as error:
            await refresh_series_catalog_from_sources(session, series_id)
        message = str(error.value)
        assert "GCD Local" in message and "2610396" in message and "[nn]" in message
        assert guidance in message
        await session.commit()
    async with sec_db() as session:
        assert (await session.get(Issue, omnibus)).page_count is None
        assert (await session.get(Series, series_id)).metadata_last_refreshed is None


async def test_unnumbered_omnibus_uses_exact_sale_date_through_refresh(
    authenticated_client, sec_db, omnibus
):
    client = authenticated_client
    base = f"/api/v1/issues/{omnibus}"
    result = await _preview_omnibus(client, omnibus)
    assert result.status_code == 200, result.text
    comparison = result.json()["edition_comparison"]
    assert comparison["provider"]["store_date"] == comparison["library"]["store_date"]
    assert comparison["provider"]["year"] == 2024
    assert comparison["library"]["year"] == 2023
    receipt = await client.post(
        base + "/metadata-links/confirm", json=confirmation(result.json()), headers=csrf(client)
    )
    assert receipt.status_code == 200, receipt.text
    async with sec_db() as session:
        issue = await session.get(Issue, omnibus)
        assert issue.page_count == 992
        assert issue.issue_number_text == "1" and issue.release_date == date(2024, 2, 1)
    assert receipt.json()["filled_fields"] == 1
    compared = await client.get(base + "/metadata-editor/sources")
    assert compared.status_code == 200
    assert compared.json()["sources"][0]["values"]["store_date"] == "2024-02-20"
    refreshed = await client.post(base + "/refresh-metadata", headers=csrf(client))
    assert refreshed.status_code == 200, refreshed.text
    async with sec_db() as session:
        issue = await session.get(Issue, omnibus)
        assert (issue.issue_number_text, issue.page_count, issue.store_date) == (
            "1",
            992,
            date(2024, 2, 20),
        )
        assert (await session.get(Series, issue.series_id)).year_start == 2023
        assert (await session.scalar(select(IssueExternalIdentity))).external_id == "2610396"


@pytest.mark.parametrize(
    "omnibus",
    ["uncertain", "old_dump", "different_year", "second_issue", "not_singleton", "ongoing"],
    indirect=True,
)
async def test_unnumbered_omnibus_date_cannot_replace_standalone_proof(
    authenticated_client, omnibus
):
    result = await _preview_omnibus(authenticated_client, omnibus)
    assert result.status_code == 409, result.text


@pytest.mark.parametrize("store_date", [None, date(2024, 2, 21)])
async def test_unnumbered_omnibus_needs_more_than_cover_or_end_year(
    authenticated_client, sec_db, omnibus, store_date
):
    async with sec_db.begin() as session:
        (await session.get(Issue, omnibus)).store_date = store_date
    result = await _preview_omnibus(authenticated_client, omnibus)
    assert result.status_code == 409, result.text
    assert "Store date" in result.json()["detail"]


async def test_unnumbered_omnibus_rechecks_sale_date_on_confirmation(
    authenticated_client, sec_db, omnibus
):
    client = authenticated_client
    preview = await _preview_omnibus(client, omnibus)
    assert preview.status_code == 200, preview.text
    async with sec_db.begin() as session:
        (await session.get(Issue, omnibus)).store_date = date(2024, 2, 21)
    result = await client.post(
        f"/api/v1/issues/{omnibus}/metadata-links/confirm",
        json=confirmation(preview.json()),
        headers=csrf(client),
    )
    assert result.status_code == 409, result.text
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None


@pytest.fixture
async def civil_war(authenticated_client, sec_db, tmp_path, request):
    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE gcd_series ADD COLUMN is_singleton INTEGER;
            ALTER TABLE gcd_series ADD COLUMN publishing_format TEXT;
            INSERT INTO gcd_series VALUES
                (18798,'Civil War: Opening Shot','Civil War',2006,2006,1,1,1,0,0,1,'',1,
                 'one-shot; giveaway');
            INSERT INTO gcd_issue VALUES
                (300965,18798,'[nn]','Opening Shot',1,0,NULL,'','2006-04-01','',32);
        """)
        case = getattr(request, "param", None)
        if case == "ambiguous":
            db.execute(
                "INSERT INTO gcd_issue VALUES (300966,18798,'[nn]','Second',2,0,NULL,'','','',24)"
            )
        elif case == "not_singleton":
            db.execute("UPDATE gcd_series SET is_singleton=0 WHERE id=18798")
        elif case == "current":
            db.execute("UPDATE gcd_series SET is_current=1 WHERE id=18798")
        elif case == "wrong_year":
            db.execute("UPDATE gcd_series SET year_began=2005 WHERE id=18798")
        elif case is not None:
            db.execute("UPDATE gcd_series SET publishing_format=? WHERE id=18798", (case,))
    assert (await activate(authenticated_client, path)).status_code == 200
    async with sec_db.begin() as session:
        series = Series(
            title="Civil War: Opening Shot Sketchbook", sort_title="civil war", year_start=2006
        )
        session.add(series)
        await session.flush()
        session.add(
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace="gcd",
                external_id="18798",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        issue = Issue(
            series_id=series.id, issue_number=1, issue_number_text="1", status=IssueStatus.OWNED
        )
        session.add(issue)
        await session.flush()
        return issue.id


@pytest.mark.parametrize(
    "civil_war", ["one-shot; giveaway", "graphic novel", "collected edition", ""], indirect=True
)
async def test_unnumbered_standalone_link_and_refresh(authenticated_client, sec_db, civil_war):
    client = authenticated_client
    base = f"/api/v1/issues/{civil_war}/metadata-links"
    page = await client.post(
        base + "/candidates", json={"source": "gcd_local"}, headers=csrf(client)
    )
    (row,) = page.json()["data"]["results"]
    assert (row["external_id"], row["issue_number_text"]) == ("300965", "[nn]")
    result = await client.post(
        base + "/preview",
        json={"source": "gcd_local", "external_id": "300965"},
        headers=csrf(client),
    )
    assert result.status_code == 200, result.text
    assert result.json()["candidate"]["issue_number_text"] == "[nn]"
    assert result.json()["current"]["issue_number_text"] == "1"
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None
    receipt = await client.post(
        base + "/confirm", json=confirmation(result.json()), headers=csrf(client)
    )
    assert receipt.status_code == 200, receipt.text
    refreshed = await client.post(
        f"/api/v1/issues/{civil_war}/refresh-metadata", headers=csrf(client)
    )
    assert refreshed.status_code == 200, refreshed.text
    origins = {row["field"]: row["source"] for row in (await client.get(base)).json()["origins"]}
    assert origins["page_count"] == "gcd_local" and not origins.get("issue_number_text")
    async with sec_db() as session:
        link = await session.scalar(select(IssueExternalIdentity))
        assert (link.issue_id, link.external_id, link.verification_state) == (
            civil_war,
            "300965",
            "verified",
        )
        issue = await session.get(Issue, civil_war)
        assert (issue.issue_number_text, issue.page_count, issue.status) == (
            "1",
            32,
            IssueStatus.OWNED,
        )


@pytest.mark.parametrize(
    "civil_war,local_number",
    [
        ("ambiguous", 1),
        ("not_singleton", 1),
        ("current", 1),
        ("wrong_year", 1),
        ("one-shot; giveaway", 2),
        ("graphic novel", 2),
    ],
    indirect=["civil_war"],
)
async def test_unproven_unnumbered_issue_stays_unlinked(
    authenticated_client, sec_db, civil_war, local_number
):
    client = authenticated_client
    if local_number != 1:
        async with sec_db.begin() as session:
            issue = await session.get(Issue, civil_war)
            issue.issue_number, issue.issue_number_text = local_number, str(local_number)
    result = await client.post(
        f"/api/v1/issues/{civil_war}/metadata-links/preview",
        json={"source": "gcd_local", "external_id": "300965"},
        headers=csrf(client),
    )
    assert result.status_code == 409, result.text
    assert "standalone publication" in result.json()["detail"]
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None


@pytest.mark.parametrize("change", ["catalog", "series_year", "second_local_issue"])
async def test_confirm_rejects_changed_one_shot_evidence(
    authenticated_client, sec_db, tmp_path, civil_war, change
):
    client = authenticated_client
    base = f"/api/v1/issues/{civil_war}/metadata-links"
    result = await client.post(
        base + "/preview",
        json={"source": "gcd_local", "external_id": "300965"},
        headers=csrf(client),
    )
    assert result.status_code == 200, result.text
    if change == "catalog":
        with closing(sqlite3.connect(tmp_path / "gcd.db")) as dump, dump:
            dump.execute("UPDATE gcd_series SET publishing_format='ongoing' WHERE id=18798")
    else:
        async with sec_db.begin() as session:
            issue = await session.get(Issue, civil_war)
            if change == "series_year":
                (await session.get(Series, issue.series_id)).year_start = 2007
            else:
                session.add(Issue(series_id=issue.series_id, issue_number=2, issue_number_text="2"))
    confirmed = await client.post(
        base + "/confirm", json=confirmation(result.json()), headers=csrf(client)
    )
    assert confirmed.status_code == 409, confirmed.text
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None


async def _stub_api(
    client,
    sec_app,
    monkeypatch,
    identifier,
    parent,
    sale="",
    *,
    catalog=False,
    year=2006,
    edition=False,
    edition_pages="36.000",
    edition_binding="Trade Paperback",
    sale_uncertain=False,
    series_facts=None,
    issue_facts=None,
    throttled=False,
):
    import httpx

    from pullbox.api.deps import get_settings_dep
    from pullbox.config import get_settings
    from pullbox.providers.metadata import sources
    from tests.api.test_metadata_sources_api import policy
    from tests.unit.test_gcd_api_v2 import TOKEN, issue_row, series_row, source

    settings = get_settings().model_copy(update={"metadata_gcd_api_v2_enabled": True})
    sec_app.dependency_overrides[get_settings_dep] = lambda: settings
    saved = await client.put(
        "/api/v1/metadata/sources/gcd_api_v2/production",
        json=policy(credential=TOKEN),
        headers={**csrf(client), "X-GCD-Credential-Origin": "https://www.comics.org"},
    )
    assert saved.status_code == 200, saved.text

    def handle(request):
        if throttled:
            return httpx.Response(429, headers={"Retry-After": "90"})
        if catalog and request.url.path == f"/api/v2/series/{parent}/":
            profile = dict(
                series_row(parent),
                year_began=year,
                year_ended=year,
                issue_count=1,
                active_issue_ids=[identifier],
            )
            if edition:
                profile.update(
                    name="Sentient",
                    publisher={"id": 2, "name": "TKO Studios"},
                    binding=edition_binding,
                )
            return httpx.Response(200, json={**profile, **(series_facts or {})})
        row = issue_row(identifier, "[nn]")
        if edition:
            row["key_date"] = "2019-00-00"
            row["page_count"] = edition_pages
        row["series"] = {"id": parent}
        row["on_sale_date"] = sale
        if sale_uncertain:
            row["on_sale_date_uncertain"] = True
        if catalog and sale:
            row["key_date"] = sale
        row.update(issue_facts or {})
        if catalog and request.url.path == "/api/v2/issues/":
            return httpx.Response(200, json={"count": 1, "next": None, "results": [row]})
        assert request.url.path == f"/api/v2/issues/{identifier}/"
        return httpx.Response(200, json=row)

    monkeypatch.setattr(sources, "GcdApiV2Source", lambda credential: source(handle))


async def test_missing_dump_defers_only_api_when_throttled(
    authenticated_client, sec_app, sec_db, monkeypatch, civil_war, tmp_path
):
    from pullbox.services.series_sync_waits import ProviderWaitError

    (tmp_path / "gcd.db").unlink()
    await _stub_api(authenticated_client, sec_app, monkeypatch, 300965, 18798, throttled=True)
    async with sec_db() as session:
        sid = (await session.get(Issue, civil_war)).series_id
        registry = MetadataSourceRegistry(
            await load_source_runtime(session, gcd_api_enabled=True), gcd_api_enabled=True
        )
        waits = {}
        with pytest.raises(ProviderWaitError):
            await refresh_series_catalog_from_sources(
                session, sid, registry=registry, defer_unverified=True, catalog_waits=waits
            )
        assert set(waits) == {"gcd_api_v2"}
        assert waits["gcd_api_v2"].seconds >= 90
        assert await session.scalar(select(IssueExternalIdentity)) is None


@pytest.mark.parametrize("linked", [True, False])
async def test_missing_dump_api_standalone_refresh(
    authenticated_client, sec_app, sec_db, monkeypatch, civil_war, tmp_path, linked
):
    (tmp_path / "gcd.db").unlink()
    await _stub_api(
        authenticated_client,
        sec_app,
        monkeypatch,
        300965,
        18798,
        "2006-04-01",
        catalog=True,
        series_facts={"publishing_format": "one-shot"},
        issue_facts={"volume": None},
    )
    async with sec_db.begin() as session:
        issue = await session.get(Issue, civil_war)
        issue.store_date = date(2006, 4, 1)
        sid = issue.series_id
        if linked:
            session.add(
                IssueExternalIdentity(
                    issue_id=civil_war,
                    identity_namespace="gcd",
                    external_id="300965",
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
    async with sec_db.begin() as session:
        registry = MetadataSourceRegistry(
            await load_source_runtime(session, gcd_api_enabled=True), gcd_api_enabled=True
        )
    async with sec_db() as session:
        result = await refresh_series_catalog_from_sources(
            session, sid, registry=registry, defer_unverified=True
        )
        assert not result.notices and not result.created_issue_ids
        assert (await session.scalars(select(IssueExternalIdentity))).one().external_id == "300965"
        assert (await session.get(Issue, civil_war)).issue_number_text == "1"
        await session.commit()
    response = await authenticated_client.post(
        f"/api/v1/issues/{civil_war}/refresh-metadata", headers=csrf(authenticated_client)
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("profile", "issue", "valid"),
    [
        ({}, {}, True),
        ({"active_issue_ids": [300966]}, {}, False),
        ({"active_issue_ids": [300965, 300966]}, {}, False),
        ({"publishing_format": "ongoing"}, {}, False),
        ({"is_current": True}, {}, False),
        ({"is_singleton": False}, {}, False),
        ({"year_began_uncertain": True}, {}, False),
        ({"active_issue_ids": []}, {}, False),
        ({"year_began": 2005}, {}, False),
        ({}, {"variant_of": 300966}, False),
        ({}, {"series": {"id": 18799}}, False),
        ({}, {"volume": 2}, False),
    ],
)
async def test_missing_dump_api_standalone_link(
    authenticated_client, sec_app, sec_db, monkeypatch, civil_war, tmp_path, profile, issue, valid
):
    (tmp_path / "gcd.db").unlink()
    client = authenticated_client
    await _stub_api(
        client,
        sec_app,
        monkeypatch,
        300965,
        18798,
        "2006-04-01",
        catalog=True,
        series_facts={"publishing_format": "graphic novel", **profile},
        issue_facts={"volume": None, **issue},
    )
    base = f"/api/v1/issues/{civil_war}/metadata-links"
    result = await client.post(
        base + "/preview",
        json={"source": "gcd_api_v2", "external_id": "300965"},
        headers=csrf(client),
    )
    if not valid:
        assert result.status_code == 409, result.text
        return
    assert result.status_code == 200, result.text
    confirmed = await client.post(
        base + "/confirm", json=confirmation(result.json()), headers=csrf(client)
    )
    assert confirmed.status_code == 200, confirmed.text
    async with sec_db() as session:
        assert (await session.scalar(select(IssueExternalIdentity))).external_id == "300965"


async def test_missing_dump_confirmation_rechecks_cached_parent(
    authenticated_client, sec_app, sec_db, monkeypatch, civil_war, tmp_path
):
    (tmp_path / "gcd.db").unlink()
    client = authenticated_client
    await _stub_api(
        client,
        sec_app,
        monkeypatch,
        300965,
        18798,
        "2006-04-01",
        catalog=True,
        series_facts={"publishing_format": "graphic novel"},
        issue_facts={"volume": None},
    )
    base = f"/api/v1/issues/{civil_war}/metadata-links"
    result = await client.post(
        base + "/preview",
        json={"source": "gcd_api_v2", "external_id": "300965"},
        headers=csrf(client),
    )
    assert result.status_code == 200, result.text
    async with sec_db.begin() as session:
        entries = await session.scalars(select(MetadataProviderCacheEntry))
        parent = next(e for e in entries if "edition_catalog" in e.payload.get("data", {}))
        data = parent.payload["data"]
        parent.payload = {
            **parent.payload,
            "data": {**data, "edition_catalog": {**data["edition_catalog"], "member_id": "300966"}},
        }

    async def forbidden(*args, **kwargs):
        pytest.fail("Confirmation cannot fetch a new parent")

    monkeypatch.setattr(MetadataSourceRegistry, "series", forbidden)
    confirmed = await client.post(
        base + "/confirm", json=confirmation(result.json()), headers=csrf(client)
    )
    assert confirmed.status_code == 409
    async with sec_db() as session:
        assert await session.scalar(select(IssueExternalIdentity)) is None


@pytest.mark.parametrize(
    "civil_war", ["ambiguous", "wrong_year", "current", "not_singleton"], indirect=True
)
async def test_readable_local_disagreement_cannot_be_bypassed_by_api(
    authenticated_client, sec_app, monkeypatch, civil_war
):
    client = authenticated_client
    await _stub_api(
        client,
        sec_app,
        monkeypatch,
        300965,
        18798,
        "2006-04-01",
        catalog=True,
        series_facts={"publishing_format": "one-shot"},
        issue_facts={"volume": None},
    )
    result = await client.post(
        f"/api/v1/issues/{civil_war}/metadata-links/preview",
        json={"source": "gcd_api_v2", "external_id": "300965"},
        headers=csrf(client),
    )
    assert result.status_code == 409, result.text


async def test_missing_dump_api_cached_enrichment(
    authenticated_client, sec_app, sec_db, monkeypatch, civil_war, tmp_path
):
    from pullbox.config import get_settings
    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.services import metadata_enrichment as service
    from pullbox.services.issue_editor_sources import compare_issue_sources

    (tmp_path / "gcd.db").unlink()
    settings = get_settings().model_copy(update={"metadata_gcd_api_v2_enabled": True})
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    await _stub_api(
        authenticated_client,
        sec_app,
        monkeypatch,
        300965,
        18798,
        "2006-04-01",
        catalog=True,
        series_facts={"publishing_format": "one-shot"},
        issue_facts={"volume": None},
    )
    async with sec_db.begin() as session:
        sid = (await session.get(Issue, civil_war)).series_id
        session.add(
            IssueExternalIdentity(
                issue_id=civil_war,
                identity_namespace="gcd",
                external_id="300965",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
    api = MetadataSource.GCD_API_V2
    async with sec_db() as session:
        preview = await service.preview_series_enrichment(
            session, sid, catalog=service.EnrichmentCatalog.LOCAL_CACHED, target=civil_war
        )
        assert not preview.proposal_count
        revision = next(p.revision for p in preview.selection.state.policies if p.source == api)
        online = await service.preview_online_gaps(session, preview, api, revision)
        assert online.match_review is None, online.notice
        assert any(p.key == "page_count" for p in online.preview.records[0].proposals)

    async def forbidden(*args, **kwargs):
        pytest.fail("Cached evidence must not make a network request")

    monkeypatch.setattr(MetadataSourceRegistry, "series", forbidden)
    async with sec_db() as session:
        editor = await compare_issue_sources(session, civil_war, remote=False, gcd_api_enabled=True)
        assert any(row.source == api and row.status == "ok" for row in editor.sources)
    async with sec_db() as session:
        preview = await service.preview_series_enrichment(
            session, sid, catalog=service.EnrichmentCatalog.LOCAL_CACHED, target=civil_war
        )
        await service.save_reviewed_enrichment(session, preview)
        issue = await session.get(Issue, civil_war)
        assert (issue.page_count, issue.issue_number_text) == (36, "1")


@pytest.mark.parametrize("changed_date", [False, True])
async def test_unnumbered_api_enrichment_requires_the_same_standalone_proof(
    authenticated_client, sec_app, sec_db, monkeypatch, omnibus, changed_date
):
    client = authenticated_client
    await _stub_api(client, sec_app, monkeypatch, 2610396, 209077, "2024-02-20")
    result = await _preview_omnibus(client, omnibus, "gcd_api_v2")
    assert result.status_code == 200, result.text
    if changed_date:
        async with sec_db.begin() as session:
            entry = await session.scalar(
                select(MetadataProviderCacheEntry).where(
                    MetadataProviderCacheEntry.provider_name == "gcd_api_v2"
                )
            )
            entry.payload = {
                **entry.payload,
                "data": {**entry.payload["data"], "store_date": "2024-02-21"},
            }
    confirmed = await client.post(
        f"/api/v1/issues/{omnibus}/metadata-links/confirm",
        json=confirmation(result.json()),
        headers=csrf(client),
    )
    assert confirmed.status_code == 200, confirmed.text
    async with sec_db() as session:
        issue = await session.get(Issue, omnibus)
        assert issue.issue_number_text == "1" and issue.store_date == date(2024, 2, 20)
        assert issue.page_count == (None if changed_date else 36)
        assert (await session.scalar(select(IssueExternalIdentity))).external_id == "2610396"
    assert confirmed.json()["fill_skipped"] is changed_date


@pytest.mark.parametrize(
    "identifier,sale,expected",
    [
        (2610396, "2024-02-20", 200),
        (2610396, "2024-02-21", 409),
        (2610895, "2024-02-20", 409),
    ],
)
async def test_unnumbered_omnibus_api_requires_canonical_issue_and_consistent_dates(
    authenticated_client, sec_app, monkeypatch, omnibus, identifier, sale, expected
):
    client = authenticated_client
    await _stub_api(client, sec_app, monkeypatch, identifier, 209077, sale)
    result = await _preview_omnibus(client, omnibus, "gcd_api_v2", str(identifier))
    assert result.status_code == expected, result.text
    if expected == 200:
        confirmed = await client.post(
            f"/api/v1/issues/{omnibus}/metadata-links/confirm",
            json=confirmation(result.json()),
            headers=csrf(client),
        )
        assert confirmed.status_code == 200, confirmed.text


@pytest.mark.parametrize("civil_war", ["one-shot; giveaway", "graphic novel"], indirect=True)
@pytest.mark.parametrize("identifier", [300965, 300966])
async def test_gcd_api_requires_exact_local_standalone_member(
    authenticated_client, sec_app, monkeypatch, civil_war, identifier
):
    client = authenticated_client
    await _stub_api(client, sec_app, monkeypatch, identifier, 18798)
    base = f"/api/v1/issues/{civil_war}/metadata-links"
    result = await client.post(
        base + "/preview",
        json={"source": "gcd_api_v2", "external_id": str(identifier)},
        headers=csrf(client),
    )
    if identifier == 300965:
        assert result.status_code == 200, result.text
        confirmed = await client.post(
            base + "/confirm", json=confirmation(result.json()), headers=csrf(client)
        )
        assert confirmed.status_code == 200, confirmed.text
    else:
        assert result.status_code == 409, result.text
        assert "this exact issue" in result.json()["detail"]
