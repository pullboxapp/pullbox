"""A refresh job retains the explanation, not just the last progress label."""

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from pullbox.schemas.series_metadata_links import ProviderMatch, SeriesSyncStatus
from pullbox.services.series_sync_jobs import project_sync
from pullbox.utilities.models import UtilityJob, UtilityJobLog


def test_source_rollup_keeps_fallback_separate_from_failed_lookups():
    from pullbox.schemas.metadata_sources import SourceOutcome
    from pullbox.services.series_sync_diagnostics import SyncDiagnostics

    summary = SyncDiagnostics()
    summary.record_sources(
        [
            SourceOutcome(source="gcd_local", status="not_found"),
            SourceOutcome(source="gcd_api_v2", status="ok"),
        ]
    )
    assert summary.providers == {
        "GCD Local": {"not_found": 1},
        "GCD API": {"ok": 1, "local_fallback": 1},
    }
    summary.record_sources([SourceOutcome(source="gcd_api_v2", status="timeout")])
    assert summary.providers["GCD API"] == {"ok": 1, "local_fallback": 1, "timeout": 1}


async def test_catalog_failure_records_cause_without_inventing_issue_failures(identity_probe_db):
    state = SeriesSyncStatus(run_id="a" * 32, phase="catalog", total=13)
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:

        async def save():
            await project_sync(
                db, 77, state, "operator", started=True, resume_at=None, wait_provider=None
            )

        await save()
        state.phase = "failed"
        state.notices.append(
            "The provider removed existing issue identities. Existing files were kept."
        )
        await save()
        job = await db.get(UtilityJob, state.run_id)
        assert "removed existing issue identities" in job.error_message
        assert job.failed_items == job.completed_items == 0
        logs = (await db.scalars(select(UtilityJobLog).where(UtilityJobLog.level == "ERROR"))).all()
        assert len(logs) == 1
        detail = json.loads(logs[0].extra)
        assert detail["phase"] == "catalog" and detail["series_id"] == 77
        assert detail["error_code"] == "catalog_stopped"
        assert "Existing files were kept" in logs[0].message


async def test_catalog_review_is_logged_once_and_does_not_taint_wait_or_file_phase(
    identity_probe_db,
):
    state = SeriesSyncStatus(run_id="b" * 32, phase="catalog", total=1)
    due = datetime.now(UTC) + timedelta(minutes=5)
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:

        async def save():
            await project_sync(
                db,
                3,
                state,
                "operator",
                started=True,
                resume_at=due if state.waiting else None,
                wait_provider="Metron",
            )

        await save()
        state.matches.append(
            ProviderMatch(
                issue_id=70, number="7", source="gcd_local", external_id="2783942", linked_id="42"
            )
        )
        state.wait_reason = "Metron rate limit"
        state.waiting = True
        await save()
        await save()
        job = await db.get(UtilityJob, state.run_id)
        assert job.sync_fields["resume_at"] == due.isoformat()
        state.waiting = False
        state.phase = "files"
        state.done = 1
        await save()
        state.phase = "finished"
        await save()
        logs = (await db.scalars(select(UtilityJobLog))).all()
        (warning,) = [entry for entry in logs if entry.level != "INFO"]
        assert "#7" in warning.message and "GCD Local" in warning.message
        detail = json.loads(warning.extra)
        assert detail["issue_id"] == 70 and detail["external_id"] == "2783942"
        assert detail["linked_id"] == "42" and detail["action"] == "matches"
        assert sum("rate limit" in row.message for row in logs) == 1
        assert job.warning_count == 1
