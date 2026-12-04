"""Connection safety at each Mylar import and preflight entry point."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from pullbox.core.mylar3_database import open_mylar_source
from pullbox.core.mylar3_reader import Mylar3Reader
from pullbox.services.import_mylar3_path_preflight import Mylar3PathPreflightAnalyzer
from pullbox.services.import_mylar3_paths import auto_detect_mylar3_path_map
from scripts.mylar3_import_fixture import create_mylar3_db

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    "entry",
    ["snapshot", "inventory", "series_pages", "arc_pages", "arc_preflight", "paths", "path_map"],
)
async def test_mylar_source_policy_before_first_read(
    entry: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "mylar.db"
    create_mylar3_db(db, series=[{"ComicID": "123", "ComicName": "Example"}])
    before = db.read_bytes()
    connect = sqlite3.connect
    policies: list[tuple[int, int]] = []

    def observed_connect(database: str, *, uri: bool) -> sqlite3.Connection:
        connection = connect(database, uri=uri)
        # Start with a permissive default regardless of how SQLite was compiled.
        connection.execute("PRAGMA trusted_schema=ON")

        def first_read(statement: str) -> None:
            if statement.lstrip().upper().startswith(("SELECT", "PRAGMA TABLE_")):
                connection.set_trace_callback(None)
                policies.append(
                    (
                        connection.execute("PRAGMA trusted_schema").fetchone()[0],
                        connection.execute("PRAGMA query_only").fetchone()[0],
                    )
                )

        connection.set_trace_callback(first_read)
        return connection

    monkeypatch.setattr(sqlite3, "connect", observed_connect)
    reader = Mylar3Reader(db)
    if entry == "snapshot":
        assert len((await reader.read_snapshot()).series) == 1
    elif entry == "inventory":
        assert (await reader.read_import_metadata()).series_count == 1
    elif entry == "series_pages":
        assert len([page async for page in reader.iter_import_series_pages()]) == 1
    elif entry == "arc_pages":
        assert not [page async for page in reader.iter_import_story_arc_pages()]
    elif entry == "arc_preflight":
        assert (await reader.read_story_arc_preflight()).arcs_count == 0
    elif entry == "paths":
        Mylar3PathPreflightAnalyzer._read_locations(db)
    else:
        auto_detect_mylar3_path_map(db)

    assert policies and all(policy == (0, 1) for policy in policies), policies
    assert db.read_bytes() == before


@pytest.mark.parametrize("reported_setting", [None, (1,)])
def test_unconfirmed_schema_policy_closes_source(
    reported_setting: tuple[int] | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = Mock(spec=sqlite3.Connection)
    connection.execute.return_value.fetchone.return_value = reported_setting
    monkeypatch.setattr(sqlite3, "connect", Mock(return_value=connection))

    with pytest.raises(sqlite3.DatabaseError, match="schema trust"):
        open_mylar_source(tmp_path / "mylar.db")

    connection.close.assert_called_once_with()
