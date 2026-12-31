"""Safety and bounded reads against the observed GCD SQLite schema."""

import asyncio
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.gcd_local_database import (
    GcdDatabaseError,
    disk_read,
    open_readonly,
    validate_candidate,
)
from pullbox.schemas.metadata_sources import SeriesDiscoveryQuery
from tests.api.test_gcd_local import gcd_dump


async def test_series_publication_choices_only_on_exact_linked_detail(tmp_path):
    from pullbox.services.series_editor_sources import _values

    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
          ALTER TABLE gcd_series ADD COLUMN country_id INTEGER;
          ALTER TABLE gcd_series ADD COLUMN color TEXT;
          ALTER TABLE gcd_series ADD COLUMN dimensions TEXT;
          ALTER TABLE gcd_series ADD COLUMN paper_stock TEXT;
          ALTER TABLE gcd_series ADD COLUMN binding TEXT;
          ALTER TABLE gcd_series ADD COLUMN publishing_format TEXT;
          ALTER TABLE gcd_series ADD COLUMN publication_type_id INTEGER;
          CREATE TABLE gcd_series_publication_type(id INTEGER PRIMARY KEY,name TEXT);
          INSERT INTO gcd_series_publication_type VALUES(1,'book');
          UPDATE gcd_series SET publication_type_id=1,publishing_format='collected edition';
          ALTER TABLE gcd_series ADD COLUMN year_began_uncertain INTEGER;
          ALTER TABLE gcd_series ADD COLUMN year_ended_uncertain INTEGER;
          CREATE TABLE stddata_country(id INTEGER PRIMARY KEY,code TEXT);
          INSERT INTO stddata_country VALUES(1,'us');
          UPDATE gcd_series SET country_id=1, color='color', dimensions='standard',
            paper_stock='glossy', binding='stapled', year_began_uncertain=0,
            year_ended_uncertain=1,notes='Issue A & B';
        """)
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    profile = (await adapter.series("2999")).data
    assert profile.publication_type == "book" and profile.publishing_format == "collected edition"
    choices = _values(profile)
    assert {
        "country": "US",
        "year_start_uncertain": "Exact",
        "year_end_uncertain": "Approximate",
        "color": "color",
        "dimensions": "standard",
        "paper_stock": "glossy",
        "binding": "stapled",
        "publication_notes": "Issue A & B",
    }.items() <= choices.items()
    assert "year_end_uncertain" not in _values((await adapter.series("3001")).data)
    assert "publication_frequency" not in choices and "imprint" not in choices


def test_series_publication_choices_are_separate_from_automatic_fields():
    from pullbox.providers.metadata import gcd_api_normalization, metron_normalization
    from pullbox.services.series_editor_sources import _values

    row = {
        "id": 21,
        "name": "Example",
        "country": "gb",
        "color": "colour",
        "notes": "Catalog notes",
        "dimensions": "digest",
        "paper_stock": "newsprint",
        "binding": "glued",
        "publishing_format": "ongoing series",
    }
    gcd = gcd_api_normalization.series(row)
    assert not gcd_api_normalization.series(row, detail=False).publication_choices
    values = _values(gcd)
    assert {
        "country": "GB",
        "publication_notes": "Catalog notes",
        "dimensions": "digest",
        "paper_stock": "newsprint",
        "color": "colour",
        "binding": "glued",
    }.items() <= values.items()
    assert "publication_frequency" not in values and "year_start_uncertain" not in values
    metron = metron_normalization.series(
        {"id": 52, "name": "Example", "imprint": {"id": 3, "name": "Vertigo"}}, detail=True
    )
    assert _values(metron)["imprint"] == "Vertigo"
    assert "imprint" not in metron.model_dump()


def test_external_read_compiles_bound_in_parameters(tmp_path):
    from sqlalchemy import select

    from pullbox.providers.metadata.gcd_local_database import ISSUE, rows

    path = gcd_dump(tmp_path / "gcd.db")
    with open_readonly(path, threading.Event(), time.monotonic() + 1) as db:
        assert [row[0] for row in rows(db, select(ISSUE.c.id).where(ISSUE.c.id.in_([10, 12])))] == [
            10,
            12,
        ]


def test_series_count_uses_series_index_not_low_selectivity_deleted_index(tmp_path):
    from sqlalchemy.dialects.sqlite import dialect

    from pullbox.providers.metadata.gcd_local import SERIES, series_query

    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE INDEX idx_gcd_issue_deleted ON gcd_issue(deleted)")
        query = (
            series_query().where(SERIES.c.id == 2999).compile(dialect=dialect(paramstyle="named"))
        )
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + str(query), query.params)]
    assert not any("idx_gcd_issue_deleted" in detail for detail in plan)
    assert any("issue_series" in detail for detail in plan)


async def test_validated_connection_cannot_write_and_new_columns_are_allowed(tmp_path):
    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE gcd_series ADD COLUMN future_column TEXT")
    snapshot = await validate_candidate(str(path))
    assert snapshot.signature[2] == path.stat().st_size
    with open_readonly(path, threading.Event(), time.monotonic() + 1) as db:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM gcd_series")
        assert db.execute("PRAGMA query_only").fetchone()[0] == 1


@pytest.mark.parametrize(
    "label",
    [
        None,
        "Parental Advisory",
        "Ages 15+",
        "Ages 13+",
        "Suggested for Mature Readers",
        "",
        "x" * 129,
        "Teen\nBad",
    ],
)
async def test_issue_content_rating_is_optional_and_lossless(tmp_path, label):
    path = gcd_dump(tmp_path / "gcd.db")
    if label is not None:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("ALTER TABLE gcd_issue ADD COLUMN rating TEXT")
            db.execute("UPDATE gcd_issue SET rating = ? WHERE id = 10", (label,))
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    result = (await adapter.issue("10")).data
    expected = label if label and label.isprintable() and len(label) <= 128 else None
    assert result.content_rating == expected
    assert result.issue_number_text == "13a"


@pytest.mark.parametrize(
    ("pages", "flag", "label"), [(32, 1, "32?"), (32.125, 0, "32.125"), (0, 0, "0")]
)
async def test_local_gcd_catalog_pages_preserve_precision_and_uncertainty(
    tmp_path, pages, flag, label
):
    from pullbox.services.issue_editor_sources import _values

    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE gcd_issue ADD COLUMN page_count_uncertain INTEGER")
        db.execute(
            "UPDATE gcd_issue SET page_count=?, page_count_uncertain=? WHERE id=10",
            (pages, flag),
        )
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    profile = (await adapter.issue("10")).data
    assert _values(profile)["page_count"] == label
    if flag or pages != int(pages):
        assert profile.page_count is None


@pytest.mark.parametrize(
    ("frequency", "flag", "expected"),
    [
        ("monthly", 0, "Monthly"),
        ("monthly except in March", 0, "monthly except in March"),
        ("Eight times a year", 0, "Eight times a year"),
        ("monthly", 1, None),
        ("", 0, None),
        ("bad\nvalue", 0, None),
        ("x" * 256, 0, None),
    ],
)
async def test_issue_frequency_from_indicia_only(tmp_path, frequency, flag, expected):
    from pullbox.services.issue_editor_sources import _values

    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE gcd_issue ADD COLUMN indicia_frequency TEXT")
        db.execute("ALTER TABLE gcd_issue ADD COLUMN no_indicia_frequency INTEGER")
        db.execute(
            "UPDATE gcd_issue SET indicia_frequency=?,no_indicia_frequency=? WHERE id=10",
            (frequency, flag),
        )
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    values = _values((await adapter.issue("10")).data)
    assert values.get("publication_frequency") == expected
    assert "imprint" not in values


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("On-sale date from DC Releases #28.", "On-sale date from DC Releases #28."),
        ("  A & B\r\n\r\n<Second>  ", "A & B\n\n<Second>"),
        ("Claim [CVDB12]", None),
        ("x" * 4097, None),
    ],
)
async def test_gcd_issue_notes_are_optional_prose_not_a_summary(tmp_path, raw, expected):
    from pullbox.providers.metadata import gcd_api_normalization
    from pullbox.services.issue_editor_sources import _values

    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_issue SET notes=? WHERE id=10", (raw,))
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    row = {"id": 10, "series": {"id": 2999}, "number": "13a", "notes": raw}
    for profile in ((await adapter.issue("10")).data, gcd_api_normalization.issue_detail(row)):
        assert profile.description is None
        assert _values(profile).get("notes") == expected
    assert gcd_api_normalization.issue(row).description is None


async def test_series_labels_use_exact_series_and_never_partial_keywords(tmp_path):
    from pullbox.services.series_editor_sources import _values

    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE django_content_type(id INTEGER PRIMARY KEY, app_label TEXT, model TEXT);
            CREATE TABLE taggit_tag(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE taggit_taggeditem(
                id INTEGER PRIMARY KEY, tag_id INTEGER, object_id INTEGER, content_type_id INTEGER);
            INSERT INTO django_content_type VALUES
                (1,'gcd','story'),(2,'other','series'),(3,'gcd','issue'),(77,'gcd','series');
            INSERT INTO taggit_tag VALUES (1,'Story'),(2,'Different series'),(3,'Other model'),
                (4,'New York, NY'),(5,'Flashback'),(6,'Issue');
            INSERT INTO taggit_taggeditem VALUES (1,1,2999,1),(2,2,3001,77),(3,3,2999,2),
                (5,4,2999,77),(4,5,2999,77),(6,6,2999,3);
        """)
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    values = _values((await adapter.series("2999")).data)
    assert values["keywords"] == "Flashback\nNew York, NY"
    assert "genres" not in values
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM taggit_tag WHERE id=5")
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    assert "keywords" not in _values((await adapter.series("2999")).data)


def test_series_labels_gcd_api_only_complete_explicit_series_keywords():
    from pullbox.providers.metadata.gcd_api_normalization import series
    from pullbox.services.series_editor_sources import _values

    data = {
        "id": 19,
        "name": "Hero",
        "keywords": ["Video games", "New York, NY"],
        "stories": [{"keywords": ["Story"]}],
    }
    detail = series(data)
    assert _values(detail)["keywords"] == "Video games\nNew York, NY"
    assert "keywords" not in detail.model_dump()
    assert "keywords" not in _values(series(data, detail=False))
    for bad in ([], ["Partial", None], ["Test", "test"], "test", list(map(str, range(129)))):
        assert "keywords" not in _values(series({**data, "keywords": bad}))


async def test_issue_keywords_use_exact_object_and_type_and_never_partial_lists(tmp_path):
    from pullbox.services.issue_editor_sources import _values

    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE django_content_type(id INTEGER PRIMARY KEY, app_label TEXT, model TEXT);
            CREATE TABLE taggit_tag(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE taggit_taggeditem(
                id INTEGER PRIMARY KEY, tag_id INTEGER, object_id INTEGER, content_type_id INTEGER);
            INSERT INTO django_content_type VALUES
                (1,'gcd','story'),(2,'other','issue'),(77,'gcd','issue');
            INSERT INTO taggit_tag VALUES (1,'Story'),(2,'Different issue'),(3,'Other model'),
                (4,'New York, NY'),(5,'Flashback');
            INSERT INTO taggit_taggeditem VALUES (1,1,10,1),(2,2,11,77),(3,3,10,2),
                (5,4,10,77),(4,5,10,77);
        """)
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    values = _values((await adapter.issue("10")).data)
    assert values["keywords"] == "Flashback\nNew York, NY"
    assert "tags" not in values
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM taggit_tag WHERE id=5")
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    assert "keywords" not in _values((await adapter.issue("10")).data)


async def test_gcd_indicia_uses_exact_issue_active_names_and_all_brands(tmp_path):
    from pullbox.services.issue_editor_sources import _values

    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE gcd_issue ADD COLUMN indicia_publisher_id INTEGER;
            ALTER TABLE gcd_issue ADD COLUMN no_brand INTEGER;
            ALTER TABLE gcd_issue ADD COLUMN indicia_pub_not_printed INTEGER;
            CREATE TABLE gcd_indicia_publisher(id INTEGER PRIMARY KEY, name TEXT, deleted INTEGER);
            CREATE TABLE gcd_issue_brand_emblem(
                id INTEGER PRIMARY KEY, issue_id INTEGER, brand_id INTEGER);
            CREATE TABLE gcd_brand(id INTEGER PRIMARY KEY, name TEXT, deleted INTEGER);
            INSERT INTO gcd_indicia_publisher VALUES (16, 'Marvel Publishing Inc.', 0);
            INSERT INTO gcd_brand VALUES (5218, 'Marvel [in horizontal box]', 0),
                (10, 'Second, Inc.', 0), (2, 'Deleted', 1), (3, 'Other issue', 0);
            INSERT INTO gcd_issue_brand_emblem VALUES (2, 10, 10), (1, 10, 5218),
                (3, 10, 2), (4, 11, 3);
            UPDATE gcd_issue SET indicia_publisher_id=16, no_brand=0 WHERE id=10;
        """)
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    values = _values((await adapter.issue("10")).data)
    assert values["indicia_publisher"] == "Marvel Publishing Inc."
    assert values["cover_brands"] == "Marvel [in horizontal box]\nSecond, Inc."
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_issue SET no_brand=1, indicia_pub_not_printed=1 WHERE id=10")
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    values = _values((await adapter.issue("10")).data)
    assert "cover_brands" not in values and "indicia_publisher" not in values


async def test_gcd_local_publication_date_preserves_printed_wording(tmp_path):
    from pullbox.services.issue_editor_sources import _values

    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE gcd_issue ADD COLUMN publication_date TEXT")
        db.execute(
            "UPDATE gcd_issue SET publication_date='December 2009', key_date='2009-12-00', "
            "on_sale_date='2009-10-21' WHERE id=10"
        )
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    values = _values((await adapter.issue("10")).data)
    assert values["publication_date"] == "December 2009"
    assert "cover_date" not in values and values["store_date"] == "2009-10-21"


async def test_gcd_catalog_and_detail_share_printed_date_precision(tmp_path):
    from pullbox.services.issue_editor_sources import _values

    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE gcd_issue ADD COLUMN publication_date TEXT")
        db.execute(
            "UPDATE gcd_issue SET publication_date='August 1985', key_date='1985-08-07' WHERE id=10"
        )
        db.execute("UPDATE gcd_issue SET publication_date='September 1, 1985' WHERE id=11")
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    catalog = (await adapter.issues("2999")).data.results
    for row, day in zip(catalog[:2], (None, "1985-09-01"), strict=True):
        detail = (await adapter.issue(row.external_id)).data
        assert row.publication_date_choice == detail.publication_date_choice
        assert _values(row).get("cover_date") == _values(detail).get("cover_date") == day


async def test_gcd_edition_choices_use_only_the_linked_wolverine_printing(tmp_path):
    from pullbox.services.issue_editor_sources import _values

    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        for column in ("price", "variant_name", "barcode", "isbn", "rating"):
            db.execute(f"ALTER TABLE gcd_issue ADD COLUMN {column} TEXT")
        db.execute("ALTER TABLE gcd_issue ADD COLUMN no_isbn INTEGER DEFAULT 0")
        db.execute("ALTER TABLE gcd_issue ADD COLUMN no_barcode INTEGER DEFAULT 0")
        db.execute("UPDATE gcd_issue SET isbn='0-306-40615-2', no_isbn=1 WHERE id=10")
        db.execute(
            "UPDATE gcd_issue SET price='2.99 USD', variant_name='Direct Edition', "
            "barcode='75960605963804111', rating='Parental Advisory' WHERE id=10"
        )
        db.execute(
            "UPDATE gcd_issue SET price='3.99 USD; 3.99 CAD', variant_name='Newsstand', "
            "barcode='07480803238912' WHERE id=13"
        )
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    row = (await adapter.issue("10")).data
    choices = _values(row)
    assert choices["prices"] == "2.99 USD"
    assert choices["upc"] == "75960605963804111"
    assert choices["gtin"] == "759606059638"
    assert "isbn" not in choices and choices["content_rating"] == "Parental Advisory"
    assert row.edition_choices.label == "Direct Edition"
    assert choices["variant_name"] == "Direct Edition"
    variant = next(v for v in row.alternate_covers if v.external_id == "13")
    assert variant.name == "Newsstand" and variant.barcode == "07480803238912"
    assert variant.price == "3.99 USD; 3.99 CAD"
    assert not variant.image_url and variant.resource_url == "https://www.comics.org/issue/13/"
    assert "printing" not in choices and "cover_type" not in choices
    assert (await adapter.issue("13")).data is None
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "UPDATE gcd_issue SET price='',barcode='',variant_name='Book Market Edition' "
            "WHERE id=10"
        )
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    assert _values((await adapter.issue("10")).data)["variant_name"] == "Book Market Edition"


async def test_gcd_pages_are_complete_stable_and_search_input_is_bound(tmp_path):
    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            "INSERT INTO gcd_issue VALUES (?,2999,?,'',?,0,NULL,'','','',32)",
            [(1000 + n, str(100 + n), 100 + n) for n in range(201)],
        )
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    profile = await adapter.series("2999")
    assert profile.data.issue_count == 204
    pages = [(await adapter.issues("2999", page=n)).data for n in (1, 2, 3)]
    assert [len(page.results) for page in pages] == [100, 100, 4]
    assert [page.next_page for page in pages] == [2, 3, None]
    assert len({row.external_id for page in pages for row in page.results}) == 204
    assert (await adapter.search(SeriesDiscoveryQuery(query="' OR 1=1 --"), 0)).results == []
    assert (await adapter.issue("13")).data is None  # Same-series variant is not a new issue.
    assert (await adapter.issue("10")).data.issue_number_text == "13a"


async def test_busy_reads_wait_for_capacity_without_starting_a_third_reader():
    started = [threading.Event(), threading.Event()]
    release = threading.Event()
    third_started = threading.Event()

    def hold(index):
        def run(stop, deadline):
            started[index].set()
            release.wait(5)

        return run

    readers = [asyncio.create_task(disk_read(hold(i))) for i in range(2)]
    try:
        for ready in started:
            assert await asyncio.to_thread(ready.wait, 2)
        queued = asyncio.create_task(disk_read(lambda *_: third_started.set()))
        cancelled = asyncio.create_task(disk_read(lambda *_: pytest.fail("Cancelled read ran")))
        await asyncio.sleep(0)
        cancelled.cancel()
        assert not third_started.is_set()
    finally:
        release.set()
        await asyncio.gather(*readers)
    await queued
    assert third_started.is_set()
    with pytest.raises(asyncio.CancelledError):
        await cancelled


async def test_disk_cancellation_stops_and_drains_owned_work():
    started = threading.Event()
    stopped = threading.Event()

    def work(stop, deadline):
        started.set()
        stop.wait(2)
        stopped.set()
        return 1

    task = asyncio.create_task(disk_read(work, validation=True))
    for _ in range(100):
        if started.is_set():
            break
        await asyncio.sleep(0.001)
    assert started.is_set()
    with pytest.raises(GcdDatabaseError, match="busy"):
        await disk_read(work, validation=True)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()
    assert await disk_read(lambda stop, deadline: 2, validation=True) == 2


async def test_disconnected_settings_request_cancels_validation(monkeypatch):
    from pullbox.services import gcd_local_activation as activation

    stopped = asyncio.Event()

    async def validate(_path):
        stopped.set()
        return None

    disconnect = asyncio.get_running_loop().create_future()
    disconnect.set_result(None)

    monkeypatch.setattr(activation, "validate_candidate", validate)
    with pytest.raises(GcdDatabaseError, match="cancelled"):
        await activation.validate_for_request("/candidate.db", disconnect)
    assert stopped.is_set()


async def test_disconnect_joins_an_inflight_candidate_validation(monkeypatch):
    from pullbox.services import gcd_local_activation as activation

    started, stopped = asyncio.Event(), asyncio.Event()

    async def validate(_path):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(activation, "validate_candidate", validate)
    disconnect = asyncio.get_running_loop().create_future()
    validation = asyncio.create_task(activation.validate_for_request("/candidate.db", disconnect))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        disconnect.set_result(None)
        with pytest.raises(GcdDatabaseError, match="cancelled"):
            await asyncio.wait_for(validation, timeout=2)
        assert stopped.is_set()
    finally:
        validation.cancel()
        await asyncio.gather(validation, return_exceptions=True)


async def test_saturated_readers_report_temporary_unavailability(tmp_path, monkeypatch):
    from pullbox.providers.metadata import gcd_local_database as database
    from pullbox.schemas.metadata_sources import SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceError

    snapshot = await validate_candidate(str(gcd_dump(tmp_path / "gcd.db")))
    monkeypatch.setattr(database, "_READ_SLOTS", threading.BoundedSemaphore(0))
    with pytest.raises(MetadataSourceError) as failed:
        await GcdLocalSource(snapshot).check()
    assert failed.value.status is SourceStatus.UNAVAILABLE
