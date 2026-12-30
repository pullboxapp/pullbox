"""Older snapshots must not enter a PostgreSQL rehearsal without copy-only validation."""

import hashlib
import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from types import SimpleNamespace

import pytest

from pullbox.models import Base
from pullbox.services.backup_service import BackupService
from pullbox.services.database_migration_preflight import SOURCE_REVISION, inspect_migration_backup
from tests.integration import test_database_migration_preflight as preflight
from tests.integration import test_postgres_transfer_rehearsal as trial
from tests.integration import test_postgres_transfer_stage as staging
from tests.integration.test_database_migration_target import _migrate

STABLE = "n5h6i7j8k901"
EDGE = "p3d456789abc"


@pytest.fixture(scope="module")
def stable(tmp_path_factory):
    path = tmp_path_factory.mktemp("stable") / "v1.db"
    _migrate(f"sqlite+aiosqlite:///{path}", "upgrade", STABLE)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO series(id,title,sort_title,status,issue_count,monitored,comicvine_id) "
            "VALUES (71,'Private title','fixture','ENDED',1,true,707)"
        )
        db.execute(
            "INSERT INTO issues(id,series_id,issue_number,status,issue_type) "
            "VALUES(83,71,1,'OWNED','issue')"
        )
        db.execute("INSERT INTO library_roots(id,name,path,enabled) VALUES(1,'Root','/fixture',1)")
        db.execute(
            "INSERT INTO library_files(id,issue_id,library_root_id,file_name,file_path,file_size,"
            "file_format,file_modified_at,match_confidence,has_comicinfo) "
            "VALUES(47,83,1,'a.cbz','/fixture/a.cbz',4227910479,'CBZ',CURRENT_TIMESTAMP,'HIGH',1)"
        )
    return path


@pytest.fixture
def legacy(stable, tmp_path):
    return shutil.copyfile(stable, tmp_path / "original #1.db")


def inspect(path):
    return inspect_migration_backup(path, configured_url="sqlite:///:memory:")


def test_rejection_upgrade_keeps_retired_ids_and_verifies_new_counter(legacy, tmp_path):
    from pullbox.services import migration_upgrade
    from pullbox.services.migration_backup_input import BackupInputError

    _migrate(f"sqlite+aiosqlite:///{legacy}", "upgrade", "a60534bc5678")
    with closing(sqlite3.connect(legacy)) as db, db:
        for key in ("one", "two"):
            db.execute(
                "INSERT INTO pending_matches(issue_id,release_title,download_url,is_torrent,"
                "confidence,match_details,status) VALUES(83,'Book 1',?,0,'low',?,'rejected')",
                (key, json.dumps({"resolution_reason": "match_rejected"})),
            )
    plan = migration_upgrade.plan_upgrade(legacy, "a60534bc5678", SOURCE_REVISION)
    copy = shutil.copyfile(legacy, tmp_path / "upgraded.db")
    migration_upgrade._upgrade(copy, SOURCE_REVISION)
    with closing(sqlite3.connect(legacy)) as src, closing(sqlite3.connect(copy)) as dst:
        old = {"pending_matches": 2}
        new = {**old, "intervention_decisions": 1}
        migration_upgrade.verify_upgrade(src, dst, old, new, plan)
        dst.execute("UPDATE sqlite_sequence SET seq=99 WHERE name='intervention_decisions'")
        with pytest.raises(BackupInputError):
            migration_upgrade.verify_upgrade(src, dst, old, new, plan)


def test_preflight_only_plans_verified_upgrade(legacy, monkeypatch, capsys):
    before = legacy.read_bytes(), legacy.stat().st_mtime_ns
    code, report = preflight.run_cli(monkeypatch, capsys, legacy)
    assert code == 1 and not report["source_checks_passed"] and not report["cutover_ready"]
    assert set(report["blockers"]) == {"upgrade_required"}
    assert report["source_revision"] == STABLE
    assert len(report["tables"]) == 51
    plan = report["upgrade_plan"]
    assert plan["source_sha256"] == hashlib.sha256(before[0]).hexdigest()
    assert plan["revisions"][-1] == SOURCE_REVISION and EDGE in plan["revisions"]
    assert all(plan["descriptions"][key] for key in plan["revisions"])
    assert plan["available_bytes"] >= plan["required_bytes"] > len(before[0])
    assert len(plan["confirmation"]) == 64
    assert before == (legacy.read_bytes(), legacy.stat().st_mtime_ns)
    assert list(legacy.parent.iterdir()) == [legacy]


@pytest.mark.parametrize(
    ("statement", "reason"),
    [
        ("UPDATE issues SET issue_type='unknown'", "issue_classification"),
        ("UPDATE issues SET series_id=99", "foreign_key_violation"),
        ("ALTER TABLE issues ADD COLUMN extra TEXT", "schema_mismatch"),
        ("UPDATE alembic_version SET version_num='p3d456789abc'", "schema_mismatch"),
        ("CREATE VIEW private AS SELECT * FROM issues", "schema_mismatch"),
    ],
)
def test_bad_originals_never_get_a_confirmation(legacy, statement, reason):
    with closing(sqlite3.connect(legacy)) as db, db:
        db.execute(statement)
    report = inspect(legacy)
    assert reason in report.blockers and report.upgrade_plan is None


def test_rehearsal_rejects_stale_approval_before_target(legacy):
    token = inspect(legacy).upgrade_plan.confirmation
    with closing(sqlite3.connect(legacy)) as db, db:
        db.execute("UPDATE issues SET issue_number=2")
    code, report = trial.run(legacy, 16, "--confirm-upgrade", token)
    assert code == 1 and not report["target_started"]
    assert "upgrade_confirmation_mismatch" in report["blockers"]


def test_confirmed_rehearsal_cannot_override_pending_work(legacy):
    token = inspect(legacy).upgrade_plan.confirmation
    with closing(sqlite3.connect(legacy)) as db, db:
        db.execute(
            "INSERT INTO utility_jobs(id,job_type,state,display_name) "
            "VALUES('j','file_convert','CANCELLING','Private title')"
        )
    code, report = trial.run(legacy, 16, "--confirm-upgrade", token)
    assert code == 1 and not report["target_started"]
    assert set(report["blockers"]) == {"utility_jobs"}
    assert "upgrade_plan" not in report and "upgrade" not in report


def test_rehearsal_approval_does_not_authorize_live_input_or_direct_staging(legacy):
    assert inspect(legacy).upgrade_plan
    report = inspect_migration_backup(legacy, configured_url=f"sqlite:///{legacy}")
    assert report.upgrade_plan is None and "configured_database" in report.blockers
    code, blocked = staging.stage(legacy, "postgresql+asyncpg://owner@127.0.0.1:1/unreachable")
    assert code == 1 and set(blocked["blockers"]) == {"upgrade_required"}
    assert not blocked["target_closed"] and not blocked["rows_verified"]


def test_lack_of_scratch_space_blocks_plan(legacy, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
    report = inspect(legacy)
    assert "upgrade_space" in report.blockers and report.upgrade_plan is None


@pytest.mark.parametrize(
    ("fault", "blocker"),
    [
        ("interrupted", "upgrade_failed"),
        ("row", "upgrade_data_mismatch"),
        ("count", "upgrade_data_mismatch"),
        ("character_sequence", "upgrade_data_mismatch"),
        ("missing_sequence", "upgrade_data_mismatch"),
        ("unfinished", "archive_metadata_publications"),
        ("invalid_layout", "schema_mismatch"),
    ],
)
def test_bad_copy_is_removed_before_any_target_starts(legacy, monkeypatch, capsys, fault, blocker):
    from pullbox.services import migration_upgrade

    monkeypatch.syspath_prepend(str(trial.ROOT / "scripts"))
    import rehearse_postgres_transfer as rehearsal

    if fault.endswith("_sequence"):
        _migrate(f"sqlite+aiosqlite:///{legacy}", "upgrade", EDGE)
        with closing(sqlite3.connect(legacy)) as original_db, original_db:
            original_db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('story_arcs',876)")
    original = legacy.read_bytes()
    token = inspect(legacy).upgrade_plan.confirmation
    migrate = migration_upgrade._upgrade
    paths = []

    def damaged(path, revision):
        paths.append(path)
        assert path != legacy and path.stat().st_mode & 0o077 == 0
        assert path.parent.stat().st_mode & 0o077 == 0
        if fault == "interrupted":
            raise RuntimeError("private token")
        migrate(path, revision)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                {
                    "row": "UPDATE series SET title='different'",
                    "count": "DELETE FROM library_files",
                    "character_sequence": (
                        "UPDATE sqlite_sequence SET seq=1 WHERE name='library_characters'"
                    ),
                    "missing_sequence": "DELETE FROM sqlite_sequence WHERE name='story_arcs'",
                    "unfinished": (
                        "INSERT INTO archive_metadata_publications "
                        "(operation_id,active_path_key,revision,state,plan_json) "
                        "VALUES('work','path',1,'review','{}')"
                    ),
                    "invalid_layout": "ALTER TABLE issues ADD COLUMN unexpected TEXT",
                }[fault]
            )

    monkeypatch.setattr(migration_upgrade, "_upgrade", damaged)
    monkeypatch.setattr(rehearsal, "_container", lambda _: pytest.fail("started a target"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "rehearse",
            "--backup",
            str(legacy),
            "--postgres-major",
            "16",
            "--confirm-upgrade",
            token,
        ],
    )
    assert rehearsal.main() == 1
    output = capsys.readouterr()
    assert "private token" not in output.out + output.err
    report = json.loads(output.out)
    assert set(report["blockers"]) == {blocker}
    assert not report["target_started"] and not report["rehearsal_passed"]
    assert len(paths) == 1 and not paths[0].parent.exists()
    assert legacy.read_bytes() == original


@pytest.mark.parametrize("revision", [STABLE, EDGE])
@pytest.mark.parametrize("major", [16, 18])
def test_populated_release_backup_to_postgresql(legacy, tmp_path, revision, major):
    if os.environ.get("PULLBOX_TEST_MIGRATION_TARGET_DOCKER") != "1":
        pytest.skip("opt in to disposable PostgreSQL containers")
    if revision == EDGE:
        _migrate(f"sqlite+aiosqlite:///{legacy}", "upgrade", EDGE)
        snapshot = {
            "entity_kind": "issue",
            "values": {"age_rating": "Teen", "upc": "036000291452"},
            "origins": [{"field": key, "user_override": True} for key in ("age_rating", "upc")],
        }
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute(
                "INSERT INTO issue_metadata_baselines(issue_id,revision,snapshot_json) "
                "VALUES(83,1,?)",
                (json.dumps(snapshot),),
            )
    archive = BackupService(tmp_path / "exports", legacy).create_backup()
    source = tmp_path / "exports" / archive.filename
    plan = inspect(source).upgrade_plan
    code, report = trial.run(source, major, "--confirm-upgrade", plan.confirmation)
    assert code == 0, report
    assert report["rehearsal_passed"] and not report["cutover_ready"]
    assert report["source_revision"] == revision
    assert report["upgrade"]["original_tables_verified"] == (51 if revision == STABLE else 69)
    assert report["upgrade"]["normalized_issue_types"] == int(revision == STABLE)
    assert report["upgrade"]["updated_rating_baselines"] == int(revision == EDGE)
    assert report["verified_tables"]["issue_edition_identifiers"] == int(revision == EDGE)
    assert report["verified_tables"]["library_files"] == 1
    assert report["verified_tables"]["issues"] == 1
    assert set(report["verified_tables"]) == set(Base.metadata.tables)
    assert report["verified_tables"]["content_arc_references"] == 0
    assert report["verified_tables"]["content_reprints"] == 0
    assert report["verified_tables"]["content_appearances"] == 0
    assert report["verified_tables"]["content_credits"] == 0
    assert report["verified_tables"]["content_labels"] == 0
    assert report["verified_tables"]["issue_contents"] == 0
    assert report["verified_tables"]["series_labels"] == 0
    assert report["verified_tables"]["issue_ratings"] == 0
    assert report["verified_tables"]["issue_title_entries"] == 0
    assert report["verified_tables"]["issue_links"] == 0
    assert report["verified_tables"]["issue_arc_references"] == 0
    assert report["verified_tables"]["issue_universes"] == 0
    assert report["verified_tables"]["issue_appearances"] == 0
    assert report["verified_tables"]["issue_label_names"] == 0
    assert report["verified_tables"]["issue_labels"] == 0
    assert report["verified_tables"]["issue_series_groups"] == 0
    assert report["verified_tables"]["imprints"] == 0
    assert report["verified_tables"]["issue_cover_brands"] == 0
