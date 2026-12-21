"""Exercise the operator's transfer rehearsal without passing it a target database."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from pullbox.models import Base

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def backup(tmp_path):
    db = tmp_path / "source.db"
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic/alembic.ini", "upgrade", "head"],
        cwd=ROOT,
        env={**os.environ, "PULLBOX_DB_URL": f"sqlite+aiosqlite:///{db}"},
        capture_output=True,
        check=True,
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executemany(
            "INSERT INTO series(id,title,sort_title,status,issue_count,monitored) "
            "VALUES (?,?,?,'ENDED',1,true)",
            [(71, "Private title", "a"), (99, "Parent", "b")],
        )
        conn.execute("UPDATE series SET parent_series_id=99 WHERE id=71")
        conn.execute("UPDATE series SET series_type='VOLUME' WHERE id=99")
        conn.execute(
            "INSERT INTO issues(id,series_id,issue_number,status,release_date) "
            "VALUES(83,71,0.5,'OWNED','1995-06-01')"
        )
        conn.execute(
            "UPDATE system_config SET value='private token' WHERE key='search_log_retention_days'"
        )
        conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('story_arcs',876)")
        conn.execute(
            "INSERT INTO import_jobs(id,source_path,source_type,status,scan_total_files,"
            "scan_total_dirs,"
            "series_found,series_duplicate,series_matched,series_no_match,series_new,series_imported,"
            "series_failed,search_on_add,cv_match_threshold,auto_accept_high_confidence,"
            "skip_no_match) "
            "VALUES(3,'/fixture','FILESYSTEM','COMPLETED',140,1,1,0,1,0,1,1,0,false,0.8,false,false)"
        )
        conn.execute(
            "INSERT INTO import_series(id,import_job_id,status,raw_series_name,"
            "file_count,has_files)"
            "VALUES(9,3,'IMPORTED','Fixture',140,true)"
        )
        # Normal wizard writes supply their own layout snapshot, including explicit JSON nulls.
        conn.execute(
            "UPDATE import_jobs SET source_layout_snapshot=?,future_root_policy_snapshot=? "
            "WHERE id=3",
            ('{"mode":"auto","preset":null}', "null"),
        )
        conn.executemany(
            "INSERT INTO import_files(id,import_job_id,import_series_id,file_path,file_name,"
            "file_size,"
            "file_format,has_comicinfo,status,is_preferred) VALUES(?,3,9,?,'item.cbz',?,"
            "'cbz',false,?,false)",
            [
                (
                    i,
                    f"/fixture/{i}.cbz",
                    4227910479 if i == 139 else 32,
                    ("ALREADY_OWNED", "DUPLICATE_FILE", "SAFETY_APPROVED")[i % 3],
                )
                for i in range(140)
            ],
        )
    return db


def run(db, major, *options):
    with db.open("rb") as source:
        before = hashlib.file_digest(source, "sha256").digest()
    result = subprocess.run(
        [
            sys.executable,
            "scripts/rehearse_postgres_transfer.py",
            "--backup",
            str(db),
            "--postgres-major",
            str(major),
            *options,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        env={**os.environ, "PULLBOX_DB_URL": "sqlite:////not-the-snapshot.db"},
    )
    assert "Private title" not in result.stdout + result.stderr
    assert "private token" not in result.stdout + result.stderr
    assert not result.stderr
    with db.open("rb") as source:
        assert before == hashlib.file_digest(source, "sha256").digest()
    assert not list(db.parent.glob(db.name + "-*"))
    return result.returncode, json.loads(result.stdout)


@pytest.mark.parametrize("old_layout", [True, False])
@pytest.mark.parametrize("major", [16, 18])
def test_complete_verified_rehearsal(backup, major, old_layout):
    if os.environ.get("PULLBOX_TEST_MIGRATION_TARGET_DOCKER") != "1":
        pytest.skip("opt in to disposable PostgreSQL containers")
    if old_layout:
        # Preserve history and retired arc IDs through a confirmed, copy-only upgrade.
        subprocess.run(
            [
                sys.executable,
                "-m",
                "alembic",
                "-c",
                "alembic/alembic.ini",
                "downgrade",
                "n1b23456789a",
            ],
            cwd=ROOT,
            capture_output=True,
            check=True,
            env={**os.environ, "PULLBOX_DB_URL": f"sqlite+aiosqlite:///{backup}"},
        )
    else:
        with closing(sqlite3.connect(backup)) as db, db:
            db.execute(
                "INSERT INTO library_characters(id,source,external_id,universe_id,name) VALUES "
                "(1,'locg','17476','110','Knockout'),(2,'comicvine_api','1394','','Knockout')"
            )
            db.execute(
                "INSERT INTO character_matches"
                "(locg_id,target_id,scope_key,decision,revision,target_source) "
                "VALUES(1,2,?,'rejected',1,'comicvine_api')",
                ("a" * 64,),
            )
            db.execute("INSERT INTO publishers(id,name) VALUES (91,'Example Press')")
            db.execute(
                "INSERT INTO creator_profiles(id,namespace,external_id,name) VALUES "
                "(1,'metron','45','Test Writer'),(2,'locg','367','Test Writer')"
            )
            db.execute(
                "INSERT INTO creator_matches(anchor_id,target_id,scope_key,decision,revision) "
                "VALUES(1,2,?,'confirmed',1)",
                ("c" * 64,),
            )
            db.execute("UPDATE series SET publisher_id=91")
            db.execute("INSERT INTO imprints(id,publisher_id,name) VALUES(7,91,'Night Line')")
            db.execute(
                "UPDATE series SET imprint_id=7, country='US', year_start=2001, "
                "year_start_uncertain=0, year_end=2002, year_end_uncertain=1, "
                "publication_frequency='annual', color='color', dimensions='digest', "
                "paper_stock='glossy', binding='glued', publication_notes='First run' WHERE id=71"
            )
            db.execute(
                "UPDATE issues SET page_count_milli=32125, page_count_uncertain=1, "
                "imprint_id=7, publication_frequency='monthly', notes='Source: DC Releases #28.', "
                "alternative_number='0150-X', "
                "legacy_number='007-B', foc_date='2024-02-29', "
                "description_kind='synopsis', "
                "collection_title='City & Beyond', manga_volume='007-A', "
                "black_and_white='No', manga='YesAndRightToLeft', "
                "alternate_series='Event', alternate_number='003-B', alternate_count=0, "
                "main_character_or_team='Robin', review='Good.\n\nGreat ending.', "
                "indicia_publisher='Marvel Publishing Inc.', "
                "content_rating='Parental Advisory', "
                "age_classification='Mature', "
                "publication_date='December 2009', publication_date_iso='2009-12', "
                "publication_date_precision='month', publication_date_uncertain=0 "
                "WHERE id=83"
            )
            db.execute("INSERT INTO issue_label_names(id,name) VALUES(9,'Noir')")
            db.execute(
                "INSERT INTO issue_ratings(issue_id,source,score_hundredths,scale_max,"
                "vote_count,observed_at,selected) VALUES "
                "(83,'MetronInfo.xml',425,5,17,'2026-12-10 10:21:35.000000',0),"
                "(83,'custom',0,5,NULL,'2026-12-10 10:22:35.000000',1)"
            )
            db.execute(
                "INSERT INTO issue_title_entries(issue_id,kind,position,title) "
                "VALUES(83,'story_titles',0,'Intro, Part I'),(83,'story_titles',1,'Finale'),"
                "(83,'reprints',0,'Book, Vol. 1 #2')"
            )
            db.execute(
                "INSERT INTO issue_arc_references(issue_id,position,name,arc_position) "
                "VALUES(83,0,'Event',9999999999),(83,1,'Side story',NULL)"
            )
            db.execute(
                "INSERT INTO issue_links(issue_id,position,url,is_primary) "
                "VALUES(83,0,'https://publisher.example/issue',0),"
                "(83,1,'https://publisher.example/preview',1)"
            )
            db.execute(
                "INSERT INTO issue_universes(issue_id,position,name,designation) "
                "VALUES(83,0,'Earth','001'),(83,1,'Earth','Prime'),(83,2,'Elsewhere',NULL)"
            )
            db.execute(
                "INSERT INTO issue_appearances(issue_id,kind,position,name,source,resource_id) "
                "VALUES(83,'teams',0,'Romans','metron_api','15'),"
                "(83,'locations',0,'Rome',NULL,NULL)"
            )
            db.execute(
                "INSERT INTO issue_labels(issue_id,kind,label_id,position) "
                "VALUES(83,'tags',9,0),(83,'genres',9,0),(83,'keywords',9,0)"
            )
            db.execute(
                "INSERT INTO series_labels(series_id,kind,label_id,position) "
                "VALUES(71,'genres',9,0),(71,'keywords',9,0)"
            )
            db.execute(
                "INSERT INTO issue_contents(issue_id,source,external_id,issue_external_id,"
                "series_external_id,sequence_number,content_type,title_inferred,"
                "page_count_thousandths,page_count_uncertain) "
                "VALUES(83,'gcd_local','103','9000','2999',1,'comic story',1,2125,1)"
            )
            db.execute("UPDATE issue_contents SET cast_text='A cameo?' WHERE issue_id=83")
            db.execute(
                "UPDATE issue_contents SET reprint_notes='Possibly earlier' WHERE issue_id=83"
            )
            db.execute(
                "INSERT INTO content_arc_references(content_id,arc_external_id,name) "
                "SELECT id,'4','Civil War' FROM issue_contents WHERE issue_id=83"
            )
            db.execute(
                "INSERT INTO content_reprints(content_id,external_id,direction,"
                "related_issue_external_id,related_story_external_id,notes) "
                "SELECT id,'12','origin','301','32','Redrawn' FROM issue_contents WHERE issue_id=83"
            )
            db.execute(
                "INSERT INTO content_appearances(content_id,position,kind,external_id,"
                "resource_external_id,name,is_flashback,is_origin) SELECT id,0,'characters',"
                "'3','99','Sample',1,0 FROM issue_contents WHERE issue_id=83"
            )
            db.execute(
                "INSERT INTO content_credits(content_id,position,external_id,role,creator_name,"
                "creator_external_id,name_external_id,role_external_id,uncertain,is_signed,"
                "is_credited,credited_as) SELECT id,0,'123','script','Sam','19','32','1',1,0,1,"
                "'S.' FROM issue_contents WHERE issue_id=83"
            )
            db.execute(
                "INSERT INTO content_labels(content_id,position,kind,label_id,external_id) "
                "SELECT id,0,'keywords',9,'21' FROM issue_contents WHERE issue_id=83"
            )
            db.execute(
                "INSERT INTO issue_series_groups(issue_id,position,name) "
                "VALUES(83,0,'Ultimate Universe Trades'),(83,1,'Event books')"
            )
            db.execute(
                "INSERT INTO issue_cover_brands(issue_id,position,name) "
                "VALUES(83,0,'Marvel [in horizontal box]'),(83,1,'Second, Inc.')"
            )
            db.execute(
                "INSERT INTO issue_editions"
                "(id,issue_id,edition_key,variant_name,cover_type,printing,edition_format) "
                "VALUES (1,83,'library','Cover B','Foil','002','Oversized hardcover')"
            )
            db.execute(
                "INSERT INTO issue_edition_identifiers"
                "(issue_edition_id,scheme,literal,normalized,supplement) "
                "VALUES(1,'upc','036000291452 00111','036000291452','00111'),"
                "(1,'sku','001a-B/2026.12-Variant','001a-B/2026.12-Variant',NULL)"
            )
            db.execute(
                "INSERT INTO issue_edition_prices"
                "(issue_edition_id,position,country,amount,currency) "
                "VALUES(1,0,'US','3.990','USD'),(1,1,NULL,'0.00','CAD')"
            )
    options = []
    if old_layout:
        code, plan = run(backup, major)
        assert code == 1 and not plan["target_started"]
        assert set(plan["blockers"]) == {"upgrade_required"}
        options = ["--confirm-upgrade", plan["upgrade_plan"]["confirmation"]]
    code, report = run(backup, major, *options)
    assert code == 0, report
    assert report["rehearsal_passed"] and not report["cutover_ready"]
    assert set(report["verified_tables"]) == set(Base.metadata.tables)
    assert report["verified_tables"]["creator_profiles"] == (0 if old_layout else 2)
    assert report["verified_tables"]["creator_credits"] == 0
    assert report["verified_tables"]["creator_matches"] == (0 if old_layout else 1)
    assert report["verified_tables"]["library_characters"] == (0 if old_layout else 2)
    assert report["verified_tables"]["character_matches"] == (0 if old_layout else 1)
    assert report["verified_tables"]["content_arc_references"] == (0 if old_layout else 1)
    assert report["verified_tables"]["content_reprints"] == (0 if old_layout else 1)
    assert report["verified_tables"]["content_appearances"] == (0 if old_layout else 1)
    assert report["verified_tables"]["content_labels"] == (0 if old_layout else 1)
    assert report["verified_tables"]["content_credits"] == (0 if old_layout else 1)
    assert report["verified_tables"]["issue_contents"] == (0 if old_layout else 1)
    assert report["verified_tables"]["series_labels"] == (0 if old_layout else 2)
    assert report["verified_tables"]["issue_provider_observations"] == 0
    assert report["verified_tables"]["story_arc_provider_observations"] == 0
    assert report["verified_tables"]["issue_ratings"] == (0 if old_layout else 2)
    assert report["verified_tables"]["issue_title_entries"] == (0 if old_layout else 3)
    assert report["verified_tables"]["issue_links"] == (0 if old_layout else 2)
    assert report["verified_tables"]["issue_arc_references"] == (0 if old_layout else 2)
    assert report["verified_tables"]["issue_universes"] == (0 if old_layout else 3)
    assert report["verified_tables"]["issue_appearances"] == (0 if old_layout else 2)
    assert report["verified_tables"]["issue_label_names"] == (0 if old_layout else 1)
    assert report["verified_tables"]["issue_labels"] == (0 if old_layout else 3)
    assert report["verified_tables"]["issue_series_groups"] == (0 if old_layout else 2)
    assert report["verified_tables"]["imprints"] == (0 if old_layout else 1)
    assert report["verified_tables"]["issue_cover_brands"] == (0 if old_layout else 2)
    if old_layout:
        assert report["source_revision"] == "n1b23456789a"
        assert report["upgrade"]["original_tables_verified"] == 69
        assert report["upgrade"]["revision"] == "p5f423cd4567"
        assert report["verified_tables"]["issue_editions"] == 0
    else:
        assert report["verified_tables"]["issue_editions"] == 1
        assert report["verified_tables"]["issue_edition_identifiers"] == 2
        assert report["verified_tables"]["issue_edition_prices"] == 2
    assert report["verified_tables"]["series"] == 2 and report["verified_tables"]["issues"] == 1
    assert report["next_ids"]["story_arcs"] == 877
    assert report["verified_tables"]["import_files"] == 140


def test_unresolved_file_work_blocks_before_starting_target(backup):
    with closing(sqlite3.connect(backup)) as conn, conn:
        conn.execute(
            "INSERT INTO archive_metadata_publications "
            "(operation_id,active_path_key,revision,state,plan_json) "
            "VALUES('private operation','private path',1,'review','{}')"
        )
    code, report = run(backup, 16)
    assert code == 1 and "archive_metadata_publications" in report["blockers"]
    assert not report["target_started"] and not report["cutover_ready"]


@pytest.mark.parametrize(
    "sqlstate,blocker",
    [
        ("53100", "target_storage_full"),
        ("53200", "rehearsal_error"),
        ("08003", "target_connection_lost"),
        ("08006", "target_connection_lost"),
        ("57P01", "target_connection_lost"),
        ("57014", "rehearsal_error"),
    ],
)
def test_rehearsal_reports_only_confirmed_target_errors(monkeypatch, capsys, sqlstate, blocker):
    import asyncpg

    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import rehearse_postgres_transfer as rehearsal

    def interrupted(*args):
        raise asyncpg.PostgresError.new(
            {"C": sqlstate, "M": "private host: No space left on device"}
        )

    monkeypatch.setattr(rehearsal, "_run", interrupted)
    monkeypatch.setattr(
        sys, "argv", ["rehearse", "--backup", "unused.db", "--postgres-major", "16"]
    )
    assert rehearsal.main() == 1
    captured = capsys.readouterr()
    assert "private host" not in captured.out + captured.err
    report = json.loads(captured.out)
    assert not report["rehearsal_passed"] and not report["cutover_ready"]
    assert set(report["blockers"]) == {blocker}


def test_malformed_saved_layout_is_reported_without_guessing(backup):
    with closing(sqlite3.connect(backup)) as conn, conn:
        conn.execute(
            "UPDATE import_jobs SET source_layout_snapshot=?",
            ('{"schema_version"NULL,"mode":"auto"}',),
        )
    code, report = run(backup, 16)
    assert code == 1 and "invalid_import_layout" in report["blockers"]
    assert not report["target_started"]


def test_unrepresentable_value_blocks_without_silently_converting(backup):
    if os.environ.get("PULLBOX_TEST_MIGRATION_TARGET_DOCKER") != "1":
        pytest.skip("opt in to disposable PostgreSQL containers")
    with closing(sqlite3.connect(backup)) as conn, conn:
        conn.execute("UPDATE series SET monitored=2 WHERE id=71")
    code, report = run(backup, 16)
    assert code == 1 and "unrepresentable_value:series.monitored" in report["blockers"]
    assert report["target_started"] and not report["rehearsal_passed"]


async def test_same_count_different_content_fails_verification():
    from pullbox.services.migration_row_comparison import (
        RehearsalError,
        TableSnapshot,
        _hash_row,
        _verify_table,
    )

    class Target:
        async def cursor(self, query, *, prefetch):
            yield (71, "changed")

    expected = hashlib.sha256()
    _hash_row(expected, (71, "original"))
    with pytest.raises(RehearsalError, match="row_mismatch:series"):
        await _verify_table(Target(), "series", TableSnapshot(1, expected.digest(), "test"))
