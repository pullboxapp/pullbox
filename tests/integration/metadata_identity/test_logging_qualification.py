"""Compare persisted changes, runtime events and support ZIPs after reconnecting."""

import io
import json
import zipfile
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import func, select

from pullbox.config import PullboxSettings
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.operation_logging import job_scope
from pullbox.models.config import SystemConfig
from pullbox.models.metadata_baseline import MetadataChange
from pullbox.services.diagnostic_service import create_diagnostic_package
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    load_metadata_baseline,
    save_metadata_baselines,
)
from pullbox.services.metadata_journal import RETENTION_KEY, journal_evidence
from pullbox.tasks import scan_task
from tests.integration.metadata_identity.test_metadata_baselines import seed, snapshot


async def test_committed_batch_matches_both_packages_after_restart(
    identity_probe_db, tmp_path, monkeypatch
):
    engine, factory, _ = identity_probe_db
    settings = PullboxSettings(
        db_url=engine.url.render_as_string(hide_password=False),
        data_dir=tmp_path,
        logs_dir=tmp_path,
        library_root=tmp_path,
        covers_dir=tmp_path,
        temp_dir=tmp_path,
        backup_dir=tmp_path,
        secret_key="private-qualification-secret",
        startup_update_check_enabled=False,
    )
    monkeypatch.setattr("pullbox.config.get_settings", lambda: settings)
    targets = {kind: await seed(factory, kind) for kind in Kind}
    trace = {"request_id": "request-1", "operation_id": "parent-1"}
    offers = {"title": {"metron_api": 1, "comicvine_api": 2}}
    writes = [
        MetadataBaselineWrite(i, snapshot(kind, "private-qualification-title"), offers=offers)
        for kind, i in targets.items()
    ]
    with structlog.testing.capture_logs() as events:
        with job_scope("save", trace):
            async with factory.begin() as db:
                await save_metadata_baselines(db, writes, workflow="refresh")
        with job_scope("discard", trace):
            async with factory() as db:
                await save_metadata_baselines(
                    db,
                    [MetadataBaselineWrite(i, snapshot(kind), 1) for kind, i in targets.items()],
                    workflow="editor",
                )
                await db.rollback()
    await engine.dispose()
    assert "private-qualification" not in str(events)
    with (tmp_path / "pullbox.log").open("w") as log:
        for event in events:
            print(json.dumps(dict(event, timestamp=datetime.now(UTC).isoformat())), file=log)

    for profile in ("standard", "extended"):
        async with factory() as db:
            package, _ = await create_diagnostic_package(db, profile=profile)
        with zipfile.ZipFile(io.BytesIO(package)) as archive:
            assert archive.testzip() is None
            files = {name.split("/", 1)[1]: archive.read(name) for name in archive.namelist()}
        assert all(b"private-qualification" not in data for data in files.values())
        logs = [json.loads(line) for line in files["logs/pullbox.log"].splitlines()]
        [success] = [e for e in logs if e["event"] == "metadata_changes_committed"]
        [rollback] = [e for e in logs if e["event"] == "operation_rolled_back"]
        assert (
            rollback["operation_id"] == "discard" and rollback["database_result"] == "rolled_back"
        )
        assert success["operation_id"] == "save" and success["database_result"] == "committed"
        assert success["workflow"] == "refresh" and success["journaled"]
        entries = json.loads(files["metadata_changes.json"])["entries"]
        assert success["count"] == success["field_count"] == len(entries) == len(targets)
        assert ("database_evidence.json" in files) == (profile == "extended")
        for kind, local_id in targets.items():
            key = f"{kind.value}_id"
            [row] = [entry for entry in entries if entry[key] == local_id]
            assert row["correlation_id"] == success["correlation_id"] == "request-1"
            assert row["parent_operation_id"] == success["parent_operation_id"] == "parent-1"
            assert row["operation_id"] == success["operation_id"]
            assert row["revision"] == 1 and row["workflow"] == success["workflow"]
            [field] = row["decisions"]
            assert field["field"] == "title" and field["candidates"] == offers["title"]
            table = f"{kind.value}_metadata_baselines"
            summary = json.loads(files["metadata_decisions.json"])[table]
            [origin] = summary["fields"]
            assert field["new_source"] == origin["source"] == "metron_api"
            if profile == "extended":
                [baseline] = json.loads(files["database_evidence.json"])[table]
                assert baseline[key] == local_id and baseline["revision"] == row["revision"]


async def test_bounded_history_and_disabled_cleanup_leave_current_state(
    identity_probe_db, monkeypatch
):
    engine, factory, _ = identity_probe_db
    monkeypatch.setattr(scan_task, "get_session_factory", lambda: factory)
    sid = await seed(factory)
    async with factory.begin() as db:
        await save_metadata_baselines(db, [MetadataBaselineWrite(sid, snapshot())])
        db.add(SystemConfig(key=RETENTION_KEY, value="7", value_type="int"))
        same_time = datetime.now(UTC) - timedelta(days=1)
        db.add_all(
            MetadataChange(
                series_id=sid,
                workflow="link",
                operation_id=f"link-{i}",
                correlation_id="parent",
                decisions=[{"field": "provider_link", "decision": "confirmed"}],
                created_at=same_time if i else same_time - timedelta(days=8),
            )
            for i in range(201)
        )
    await engine.dispose()
    async with factory() as db:
        report = await journal_evidence(db)
        assert report["limit"] == 200
        assert [r["operation_id"] for r in report["entries"][1:]] == [
            f"link-{i}" for i in range(200, 1, -1)
        ]
    await scan_task.cleanup_history()
    async with factory.begin() as db:
        assert await db.scalar(select(func.count()).select_from(MetadataChange)) == 201
        setting = await db.scalar(select(SystemConfig).where(SystemConfig.key == RETENTION_KEY))
        setting.value = "0"
    await engine.dispose()
    with structlog.testing.capture_logs() as events:
        async with factory.begin() as db:
            assert not (await journal_evidence(db))["entries"]
            await save_metadata_baselines(
                db, [MetadataBaselineWrite(sid, snapshot(title="Updated"), 1)], workflow="editor"
            )
        await scan_task.cleanup_history()
    [summary] = [e for e in events if e["event"] == "metadata_changes_committed"]
    assert not summary["journaled"]
    [pruned] = [e for e in events if e["event"] == "metadata_journal_pruned"]
    assert pruned["count"] == 201 and pruned["database_result"] == "committed"
    async with factory() as db:
        assert not await db.scalar(select(func.count()).select_from(MetadataChange))
        saved = await load_metadata_baseline(db, Kind.SERIES, sid)
        assert saved.revision == 2 and saved.snapshot.values.title == "Updated"
