"""Interrupt a real COPY and verify the reservation before reusing the original backup."""

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from tests.integration import test_postgres_transfer_stage as stages
from tests.integration.test_database_migration_target import disposable_server

backup = stages.backup

# Hold the COPY inside the database, after an earlier table has been copied in
# the same transaction. The parent observes PgSleep rather than racing a timer.
SLOW_COPY = """
import runpy, sys
sys.path.insert(0, 'scripts')
import postgres_rehearsal_rows as rows
original = rows.table_snapshot
async def slow(db, pg, name, *args, **kwargs):
    if name == 'series':
        assert pg.is_in_transaction()
        assert await pg.fetchval('SELECT count(*) FROM public.import_files') == 140
        await pg.execute('''
            CREATE FUNCTION pg_temp.slow_copy() RETURNS trigger LANGUAGE plpgsql AS
            $$ BEGIN PERFORM pg_sleep(30); RETURN NEW; END $$;
            CREATE TRIGGER slow_copy BEFORE INSERT ON public.series
            FOR EACH ROW EXECUTE FUNCTION pg_temp.slow_copy();
        ''')
    return await original(db, pg, name, *args, **kwargs)
rows.table_snapshot = slow
runpy.run_path('scripts/stage_postgres_transfer.py', run_name='__main__')
"""


@pytest.mark.parametrize("interruption", ["outage", "cancel"])
@pytest.mark.parametrize("major", [16, 18])
def test_inflight_copy_is_never_activated(major, interruption, backup):
    original = hashlib.sha256(backup.read_bytes()).hexdigest()
    with disposable_server(major, restartable=True) as (container, server):
        db, url, sql = stages.target(server)
        ctl = ["docker", "exec", "-u", "postgres", container, "pg_ctl", "-w", "-t", "15"]
        with subprocess.Popen(
            [
                sys.executable,
                "-c",
                SLOW_COPY,
                "--backup",
                str(backup),
                "--create-offline-stage",
                "--url-stdin",
            ],
            cwd=stages.ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "PULLBOX_DB_URL": "sqlite:////unused-test-source"},
        ) as process:
            try:
                process.stdin.write(url + "\n")
                process.stdin.flush()
                deadline = time.monotonic() + 30
                while (
                    sql(
                        "postgres",
                        f"SELECT count(*) FROM pg_stat_activity WHERE datname='{db}' "
                        "AND query ILIKE 'COPY %' AND wait_event='PgSleep'",
                    )
                    != "1"
                ):
                    assert process.poll() is None, "Staging stopped before the real COPY"
                    assert time.monotonic() < deadline, "Did not observe the in-flight COPY"
                    time.sleep(0.1)
                if interruption == "outage":
                    subprocess.run([*ctl, "stop", "-m", "fast"], check=True, capture_output=True)
                else:
                    process.send_signal(signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=25)
                assert process.returncode == 1
            finally:
                if process.poll() is None:
                    process.kill()
        assert not any(value in stdout + stderr for value in (server[1], url, "Private title"))
        report = json.loads(stdout)
        assert (
            report["target_closed"] and not report["rows_verified"] and not report["cutover_ready"]
        )
        if interruption == "outage":
            subprocess.run(
                [*ctl, "start", "-l", "/tmp/restart.log"], check=True, capture_output=True
            )
        assert stages.state(sql, db) == "false:pullbox:offline-stage:incomplete"
        stages.bootstrap_is_blocked(url)
        clone = "inspect_" + uuid4().hex
        sql("postgres", f"CREATE DATABASE {clone} TEMPLATE {db}")
        assert sql(clone, "SELECT count(*) FROM import_files") == "0"
        assert hashlib.sha256(backup.read_bytes()).hexdigest() == original
        _, fresh, _ = stages.target(server)
        code, verified = stages.stage(backup, fresh)
        assert code == 0 and verified["verified_tables"]["import_files"] == 140
        assert verified["snapshot_sha256"] == original
        blocker = "target_connection_lost" if interruption == "outage" else "cancelled"
        assert blocker in report["blockers"], report["blockers"]
        message = report["blockers"][blocker].lower()
        assert "fresh" in message and "backup" in message
