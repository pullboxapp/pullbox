"""Appearances are editor suggestions, not evidence of the lead."""

import sqlite3
from contextlib import closing

import httpx

from pullbox.providers.metadata import gcd_api_normalization, metron_normalization
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.gcd_local_database import validate_candidate
from pullbox.services.issue_editor_sources import _values
from tests.unit.test_comicvine_source_reads import issue_payload
from tests.unit.test_gcd_local_credits import credited_dump
from tests.unit.test_metadata_source_adapters import api_adapter

ROW = {"id": 123, "series": {"id": 42}, "number": "1"}


async def test_comicvine_cast_uses_one_existing_detail_request():
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "status_code": 1,
                "results": issue_payload(
                    character_credits=[{"id": 1, "name": "Robin, the Boy Wonder"}],
                    team_credits=[{"id": 2, "name": "Titans"}],
                    location_credits=[{"id": 3, "name": "Gotham"}],
                ),
            },
        )

    adapter = await api_adapter(handle)
    try:
        profile = (await adapter.issue("123")).data
        assert len(calls) == 1
        assert {"character_credits", "team_credits", "location_credits"} <= set(
            calls[0].url.params["field_list"].split(",")
        )
        assert profile.featured_names == (
            ("character", "Robin, the Boy Wonder"),
            ("team", "Titans"),
        )
        assert "main_character_or_team" not in _values(profile)
        assert "characters" not in _values(profile)  # A comma would split the name.
        assert _values(profile)["teams"] == "Titans"
        assert _values(profile)["locations"] == "Gotham"
        assert profile.resource_ids == {"teams": ("2",), "locations": ("3",)}
    finally:
        await adapter.close()


def test_only_unambiguous_ids_are_bound_to_an_exact_list():
    detail = metron_normalization.issue_detail(
        dict(
            ROW,
            characters=[{"id": 42, "name": "Jo"}, {"name": "Sam"}],
            locations=[{"id": False, "name": "Town"}],
            teams=[{"id": 10, "name": "A"}, {"id": 10, "name": "B"}],
        )
    )
    assert detail.resource_ids == {"characters": ("42", None)}


def test_metron_suggestions_are_bounded_valid_names_from_detail_only():
    row = dict(
        ROW,
        characters=[
            {"name": " Storm "},
            {"name": "storm"},
            {"name": "One\nTwo"},
            {"name": "cv_issue_id: 17"},
            {"name": "x" * 256},
            {},
            None,
        ],
        teams=[{"name": "X-Men"}],
        rating={"name": "Teen"},
    )
    detail = metron_normalization.issue_detail(row)
    assert detail.featured_names == (("character", "Storm"), ("team", "X-Men"))
    assert not metron_normalization.issue(row).featured_names
    assert not {"review", "main_character_or_team"} & _values(detail).keys()
    huge = dict(ROW, characters=[{"name": str(n)} for n in range(5000)])
    assert len(metron_normalization.issue_detail(huge).featured_names) <= 128
    assert "characters" not in _values(metron_normalization.issue_detail(huge))
    exact = dict(
        ROW,
        characters=[{"name": "Jo"}, {"name": "Alex"}],
        teams=[{"name": "Titans"}],
        locations=[{"name": "Mars"}],
    )
    assert _values(metron_normalization.issue_detail(exact)) == dict(
        characters="Jo\nAlex", teams="Titans", locations="Mars"
    )
    assert not _values(metron_normalization.issue(exact))


def test_gcd_uses_only_plain_appearance_names_not_notes_or_nested_groups():
    comic = {"id": 19, "name": "comic story"}
    row = dict(
        ROW,
        stories=[
            {
                "type": comic,
                "characters": "Wolverine; Bruce Banner; Skaar; Romulus (cameo); "
                "Victor Hudson (cameo)",
            },
            {"type": comic, "characters": "Wolverine; X-Men [Storm; Logan]; Hydra; ?"},
            {"type": comic, "characters": "Skaar; cv_issue_id: 76", "notes": "Villain"},
            {"type": comic, "characters": None},
            {"type": {"id": 21, "name": "text story"}, "characters": "Prose guest"},
            {"characters": "Unclassified guest"},
        ],
    )
    names = gcd_api_normalization.issue_detail(row).featured_names
    assert names == (
        ("appearance", "Wolverine"),
        ("appearance", "Bruce Banner"),
        ("appearance", "Skaar"),
        ("appearance", "Hydra"),
    )
    assert not gcd_api_normalization.issue(row).featured_names
    assert not {"teams", "characters"} & _values(gcd_api_normalization.issue_detail(row)).keys()


async def test_gcd_local_cast_only_uses_active_stories_for_the_requested_issue(tmp_path):
    path = credited_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE gcd_story ADD COLUMN characters TEXT;
            UPDATE gcd_story SET characters='Stranger' WHERE id!=202;
            UPDATE gcd_story SET characters='Skaar; Wolverine' WHERE id=202;
            UPDATE gcd_story SET characters='' WHERE id=201;
            CREATE TABLE gcd_character_name_detail (
                id INTEGER PRIMARY KEY,name TEXT,deleted INTEGER);
            CREATE TABLE gcd_story_character (
                id INTEGER PRIMARY KEY,story_id INTEGER,character_id INTEGER,deleted INTEGER);
            CREATE TABLE gcd_group_name_detail (id INTEGER PRIMARY KEY,name TEXT,deleted INTEGER);
            CREATE TABLE gcd_group_character (
                id INTEGER PRIMARY KEY,story_id INTEGER,group_name_id INTEGER,deleted INTEGER);
            INSERT INTO gcd_character_name_detail VALUES(101,'Wolverine',0),(102,'Other',1);
            INSERT INTO gcd_story_character VALUES(301,202,101,0),(302,202,102,0);
            INSERT INTO gcd_group_name_detail VALUES(111,'X-Men',0),(112,'Hidden',0);
            INSERT INTO gcd_group_character VALUES(311,202,111,0),(312,202,112,1),(313,203,112,0);
            CREATE TABLE gcd_story_universe(id INTEGER PRIMARY KEY,story_id INT,universe_id INT);
            CREATE TABLE gcd_universe(
                id INTEGER PRIMARY KEY,name TEXT,designation TEXT,deleted INT);
            INSERT INTO gcd_universe VALUES
                (81,'Earth','001',0),(82,'Earth','004',0),(83,'Old','1',1);
            INSERT INTO gcd_story_universe VALUES(1,202,81),(2,203,82),(3,202,83),(4,202,81);
        """)
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    detail = (await adapter.issue("10")).data
    assert _values(detail)["characters"] == "Wolverine"
    assert _values(detail)["teams"] == "X-Men"
    assert detail.resource_ids == {"characters": ("101",), "teams": ("111",), "universes": ("81",)}
    assert detail.list_choices == {"characters": ("Wolverine",), "teams": ("X-Men",)}
    assert [entry.label() for entry in detail.universe_choices] == ["Earth (designation: 001)"]
    assert detail.featured_names == (
        ("character", "Wolverine"),
        ("team", "X-Men"),
        ("appearance", "Skaar"),
    )
    assert "main_character_or_team" not in _values(detail)
    assert not (await adapter.issues("2999")).data.results[0].featured_names


def test_universe_pairs_must_be_complete_and_explicit():
    for raw in (
        [{"name": "Earth"}, {"id": 90}],
        [{"name": "Earth"}, {"name": "earth"}],
        [{"name": "Earth", "designation": 616}],
        [{"name": "?"}],
    ):
        assert not metron_normalization.issue_detail(dict(ROW, universes=raw)).universe_choices
    pairs = [{"name": "Earth", "designation": "001"}, {"name": "Earth", "designation": "1"}]
    detail = metron_normalization.issue_detail(dict(ROW, universes=pairs))
    assert [item.model_dump() for item in detail.universe_choices] == pairs
