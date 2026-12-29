"""Support ZIP privacy and parity on disposable copies of both database schemas."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pullbox.config import PullboxSettings
from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.config import SystemConfig
from pullbox.models.issue import Issue
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot
from pullbox.models.metadata_baseline import SeriesMetadataBaseline
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.provider_cache import MetadataProviderCacheEntry
from pullbox.models.series import Series
from pullbox.services.diagnostic_service import create_diagnostic_package
from pullbox.utilities.models import UtilityJob, UtilityJobItem, UtilityJobLog


@pytest.mark.asyncio
async def test_diagnostic_profiles(identity_probe_db, tmp_path, monkeypatch):
    engine, factory, _ = identity_probe_db
    settings = PullboxSettings(
        db_url=engine.url.render_as_string(hide_password=False),
        data_dir=tmp_path,
        logs_dir=tmp_path,
        library_root=tmp_path,
        covers_dir=tmp_path,
        temp_dir=tmp_path,
        backup_dir=tmp_path,
        secret_key="not-for-export-bootstrap-secret",
        startup_update_check_enabled=False,
    )
    monkeypatch.setattr("pullbox.config.get_settings", lambda: settings)
    (tmp_path / "config.xml").write_text(
        '<Config other="not-for-export"><BindAddress>0.0.0.0</BindAddress>'
        "<NovelSetting>not-for-export</NovelSetting></Config>"
    )
    event = dict(
        timestamp=datetime.now(UTC).isoformat(),
        event="metadata_sync",
        provider="metron_api",
        sources=["metron_api", "locg", "not-for-export"],
        exception="password=not-for-export",
        payload={"new_field": "not-for-export"},
    )
    (tmp_path / "pullbox.log").write_text(json.dumps(event) + "\n")
    async with factory.begin() as db:
        series = Series(title="Example", sort_title="example")
        db.add(series)
        db.add(SystemConfig(key="unknown_config", value="not-for-export", value_type="secret"))
        db.add(
            MetadataSourceConfig(
                source="metron_api",
                enabled=True,
                priority=2,
                credential_secret="not-for-export",
                last_status="ok",
            )
        )
        db.add(
            UtilityJob(
                id="older-failure",
                job_type="series_metadata_sync",
                display_name="Refresh",
                state="FAILED",
                created_at="2026-02-01",
                config='{"series_id":40}',
            )
        )
        db.add(
            UtilityJob(
                id="old-warning",
                job_type="series_rescan",
                display_name="Rescan",
                state="COMPLETED",
                created_at="2026-01-01",
            )
        )
        db.add(
            UtilityJob(
                id="cancelled",
                job_type="file_metadata",
                display_name="Cancelled",
                state="CANCELLED",
                created_at="2026-01-01",
            )
        )
        for index in range(105):
            db.add(
                UtilityJob(
                    id=f"new-{index}",
                    job_type="integrity_check",
                    display_name="Recent",
                    state="COMPLETED",
                    failed_items=1 if index < 99 else 0,
                    created_at="2026-05-05",
                )
            )
        db.add(
            UtilityJob(
                id="partial",
                job_type="file_metadata",
                display_name="Sync",
                state="COMPLETED",
                failed_items=1,
                created_at="2026-04-01",
                config=json.dumps(
                    {
                        "series_propagation": {
                            "series_id": 40,
                            "previous_xml": {"title": "not-for-export"},
                            "targets": [
                                {"issue_id": 42, "file_id": 12, "review_key": "not-for-export"}
                            ],
                        }
                    }
                ),
            )
        )
        await db.flush()
        db.add(
            UtilityJobItem(
                id="review",
                job_id="old-warning",
                item_index=0,
                operation="check",
                state="SKIPPED",
                warning_message="Needs review",
            )
        )
        db.add(UtilityJobLog(job_id="cancelled", level="WARNING", message="Stopped early"))
        issue = Issue(series_id=series.id, issue_number=1, page_count=32)
        root = LibraryRoot(name="Example", path=str(tmp_path))
        db.add_all([issue, root])
        await db.flush()
        db.add(
            LibraryFile(
                issue_id=issue.id,
                library_root_id=root.id,
                file_path=str(tmp_path / "not-for-export.cbz"),
                file_name="not-for-export.cbz",
                file_size=1024,
                page_count=30,
                file_format=FileFormat.CBZ,
                file_hash="f" * 64,
                file_modified_at=datetime.now(UTC),
                original_metadata={"ComicInfo": "not-for-export"},
            )
        )
        db.add(
            IssueExternalIdentity(
                issue_id=issue.id,
                identity_namespace=IdentityNamespace.METRON,
                external_id="12345",
                verification_state=IdentityVerificationState.VERIFIED,
                evidence_kind=IdentityEvidenceKind.USER_SELECTION,
                evidence_locator="not-for-export",
            )
        )
        db.add(
            MetadataProviderCacheEntry(
                provider_name="locg",
                cache_kind="locg-budget-v1",
                cache_key="shared",
                payload={"attempts": [], "last_status": 403, "hold": "f" * 32},
                request={"secret": "not-for-export"},
                fetched_at=datetime.now(UTC),
                expires_at=datetime.now(UTC),
            )
        )
        db.add(
            SeriesMetadataBaseline(
                series_id=series.id,
                revision=3,
                snapshot_json=json.dumps(
                    {
                        "origins": [
                            {"field": "publisher", "source": "metron_api", "user_override": True}
                        ],
                        "summary": "not-for-export",
                    }
                ),
            )
        )
        from pullbox.models.metadata_baseline import MetadataChange

        db.add(
            MetadataChange(
                series_id=series.id,
                workflow="editor",
                revision=3,
                operation_id="save-3",
                correlation_id="req-3",
                decisions=[
                    {
                        "field": "publisher",
                        "new_source": "metron_api",
                        "locked": True,
                        "value": "not-for-export",
                        "candidates": {"metron_api": 2, "not-for-export": 1},
                    }
                ],
            )
        )
        db.add(
            UtilityJobItem(
                id="problem",
                job_id="partial",
                item_index=1,
                operation="series_propagation",
                state="FAILED",
                error_message="Checksum changed",
                before_state='{"target_index":0,"xml":"not-for-export"}',
            )
        )
        await db.flush()
        db.add(
            UtilityJobLog(
                job_id="partial",
                item_id="problem",
                level="ERROR",
                message="Sync blocked",
                extra='{"issue_id":42,"opaque":"not-for-export"}',
            )
        )
    for profile in ("standard", "extended"):
        async with factory() as db:
            options = {} if profile == "standard" else {"profile": "extended"}
            data, name = await create_diagnostic_package(db, **options)
            assert profile in name
            assert (
                await db.scalar(
                    select(SystemConfig.value).where(SystemConfig.key == "unknown_config")
                )
                == "not-for-export"
            )
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            assert archive.testzip() is None
            files = {path.split("/", 1)[1]: archive.read(path) for path in archive.namelist()}
        assert not any(key.endswith((".db", ".sqlite", ".sql")) for key in files)
        for key, content in files.items():
            assert b"not-for-export" not in content, key
            assert b"local-fixture-only" not in content, key
            assert b"f" * 32 not in content, key
        assert json.loads(files["manifest.json"])["profile"] == profile
        assert json.loads(files["database_stats.json"])["backend"] == engine.dialect.name
        assert ("sqlite_runtime.json" in files) == (engine.dialect.name == "sqlite")
        assert b"metron_api" in files["provider_status.json"]
        assert json.loads(files["provider_status.json"])["locg"]["metadata"]["held"] is True
        assert b"metadata_sync" in files["logs/pullbox.log"]
        assert b"metron_api,locg" in files["logs/pullbox.log"]
        job = next(j for j in json.loads(files["utility_jobs.json"]) if j["id"] == "partial")
        assert job["state"] == "COMPLETED" and job["outcome"] == "partial"
        assert b"older-failure" in files["utility_jobs.json"]
        items = json.loads(files["utility_job_items.json"])
        assert {i["id"] for i in items} == {"problem", "review"}
        item = next(i for i in items if i["id"] == "problem")
        assert (item["issue_id"], item["series_id"], item["file_id"]) == (42, 40, 12)
        assert {i["job_id"] for i in json.loads(files["utility_job_logs.json"])} == {
            "partial",
            "cancelled",
        }
        assert b"publisher" in files["metadata_decisions.json"]
        [change] = json.loads(files["metadata_changes.json"])["entries"]
        assert change["operation_id"] == "save-3" and change["correlation_id"] == "req-3"
        assert change["decisions"] == [
            {
                "field": "publisher",
                "new_source": "metron_api",
                "locked": True,
                "candidates": {"metron_api": 2},
            }
        ]
        assert ("database_evidence.json" in files) == (profile == "extended")
        if profile == "extended":
            evidence = json.loads(files["database_evidence.json"])
            row = evidence["series_metadata_baselines"][0]
            file = evidence["library_files"][0]
            assert (file["catalog_page_count"], file["file_page_count"], file["has_checksum"]) == (
                32,
                30,
                True,
            )
            assert evidence["issue_external_identities"][0]["external_id"] == "12345"
            assert row["series_id"] == series.id and row["revision"] == 3
            assert row["origins"][0]["user_override"] is True
