"""A populated v1.3.0 SQLite library for upgrade browser rehearsals."""

import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import pytest

from pullbox.services.auth_service import AuthService
from pullbox.services.whats_new_data_client import PullboxDataClientError, WhatsNewDataClient
from tests.e2e.conftest import (
    _TEST_COVER_PNG,
    _run_async_blocking,
    _running_live_server,
    _seed_usage_stats_choice,
)
from tests.integration.test_database_migration_target import _migrate


def legacy_snapshot(db_path: Path, folder: Path):
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as db:
        record = db.execute(
            """SELECT s.id, s.comicvine_id, s.monitored, i.id, i.status, f.id, f.file_path,
                      f.file_size, r.path
               FROM library_files f JOIN issues i ON i.id = f.issue_id
               JOIN series s ON s.id = i.series_id JOIN library_roots r ON r.id = f.library_root_id
               WHERE s.id = 27"""
        ).fetchall()
    files = {
        p.name: (sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns) for p in folder.iterdir()
    }
    return record, files


def seed_v130(db_path: Path, library_root: Path):
    _migrate(f"sqlite+aiosqlite:///{db_path}", "upgrade", "n5h6i7j8k901")
    library_root = library_root.resolve(strict=True)
    folder = library_root / "Legacy Series"
    folder.mkdir()
    archive = folder / "Legacy Series 001.cbz"
    with ZipFile(archive, "w") as comic:
        comic.writestr("001.png", _TEST_COVER_PNG)
        comic.writestr("ComicInfo.xml", "<ComicInfo><Series>Legacy Series</Series></ComicInfo>")
    (folder / "series.json").write_text('{"custom": "keep this field"}', encoding="utf-8")
    with closing(sqlite3.connect(db_path)) as db, db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("n5h6i7j8k901",)
        ]
        db.execute(
            "INSERT INTO users (username, password_hash, is_active) VALUES ('admin', ?, 1)",
            (AuthService.hash_password("TestPassword1!"),),
        )
        db.execute(
            "INSERT INTO library_roots (id, name, path, enabled) VALUES (1, 'Library', ?, 1)",
            (str(library_root),),
        )
        db.execute(
            """INSERT INTO series (id, comicvine_id, title, sort_title, status, issue_count,
                                   monitored, path)
               VALUES (27, 2727, 'Legacy Series', 'legacy series', 'CONTINUING', 1, 0, ?)""",
            (str(folder),),
        )
        db.execute(
            "INSERT INTO issues (id, series_id, issue_number, status) VALUES (37, 27, 1, 'OWNED')"
        )
        db.execute(
            """INSERT INTO library_files (id, issue_id, library_root_id, file_name, file_path,
                                          file_size, file_format, file_modified_at,
                                          match_confidence, has_comicinfo)
               VALUES (47, 37, 1, ?, ?, ?, 'CBZ', CURRENT_TIMESTAMP, 'HIGH', 1)""",
            (archive.name, str(archive), archive.stat().st_size),
        )
    return folder, legacy_snapshot(db_path, folder)


@pytest.fixture(scope="module")
def upgraded_library(browser_name):
    def populate(db_path, root):
        nonlocal baseline
        folder, snapshot = seed_v130(db_path, root)
        baseline = db_path, folder, snapshot

    baseline = None
    with (
        patch.object(
            WhatsNewDataClient, "_get_json", side_effect=PullboxDataClientError("Offline fixture")
        ),
        _running_live_server(before_migration=populate) as url,
    ):
        assert baseline is not None
        _run_async_blocking(_seed_usage_stats_choice())
        yield url, baseline


@pytest.fixture(scope="module")
def seeded_server(upgraded_library):
    return upgraded_library[0]
