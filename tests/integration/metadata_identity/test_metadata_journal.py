"""Committed metadata evidence, independent of the database backend."""

from datetime import UTC, datetime, timedelta

import pytest
import structlog
from sqlalchemy import delete, select

from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.models import Issue, Series, StoryArc
from pullbox.models.config import SystemConfig
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from tests.integration.metadata_identity.test_metadata_baselines import seed, snapshot


def test_manual_sources_and_pinned_inheritance_are_not_provider_refreshes():
    from pullbox.services.metadata_journal import field_changes

    original = snapshot()
    for source in [None, "locg", "series.json"]:
        origin = original.origins[0].model_copy(
            update={"source": None, "copied_from": source, "provider_managed": True}
        )
        modified = original.model_copy(
            update={
                "origins": (origin,),
                "values": original.values.model_copy(update={"title": "custom-title"}),
            }
        )
        [entry] = field_changes(original, modified, workflow="editor")
        assert entry["new_source"] == (source or "custom")
        assert entry["reason"] == ("explicit_selection" if source else "manual_edit")
        assert not entry["locked"]
    inherited = origin.model_copy(
        update={
            "pinned_from": "series",
            "copied_from": "locg",
            "provider_managed": False,
            "user_override": True,
        }
    )
    [entry] = field_changes(
        original, modified.model_copy(update={"origins": (inherited,)}), workflow="editor"
    )
    assert entry["inherited_from"] == "series" and entry["new_source"] == "locg"
    assert entry["reason"] == "inherited_selection"


@pytest.mark.parametrize("kind", list(Kind))
async def test_journal_tracks_only_committed_deltas_and_protection(
    identity_probe_db, kind, monkeypatch
):
    from pullbox.services import metadata_journal

    # A previous API fixture can have cached a processor chain before capture_logs.
    monkeypatch.setattr(
        metadata_journal, "logger", structlog.wrap_logger(None, cache_logger_on_first_use=False)
    )
    _, factory, _ = identity_probe_db
    iid = await seed(factory, kind)
    initial = snapshot(kind, "secret-title-canary")
    observed = initial.origins[0].model_copy(update={"observed_at": datetime.now(UTC)})
    same = initial.model_copy(update={"origins": (observed,)})
    locked = same.model_copy(
        update={"origins": (observed.model_copy(update={"user_override": True, "source": None}),)}
    )
    blank = locked.model_copy(update={"values": locked.values.model_copy(update={"title": None})})
    with (
        structlog.testing.capture_logs() as logs,
        structlog.contextvars.bound_contextvars(request_id="request-A"),
    ):
        async with factory.begin() as db:
            await save_metadata_baselines(db, [MetadataBaselineWrite(iid, initial)])
            assert not any(row["event"] == "metadata_changes_committed" for row in logs)
        async with factory.begin() as db:
            await save_metadata_baselines(db, [MetadataBaselineWrite(iid, same, 1)])
        async with factory() as db:
            await save_metadata_baselines(
                db, [MetadataBaselineWrite(iid, locked, 2)], workflow="editor"
            )
            await db.rollback()
        async with factory.begin() as db:
            await save_metadata_baselines(
                db, [MetadataBaselineWrite(iid, locked, 2)], workflow="editor"
            )
            await save_metadata_baselines(
                db, [MetadataBaselineWrite(iid, blank, 3)], workflow="editor"
            )
    from pullbox.models.metadata_baseline import MetadataChange

    async with factory.begin() as db:
        rows = list(await db.scalars(select(MetadataChange).order_by(MetadataChange.id)))
        assert [r.revision for r in rows] == [1, 3, 4]
        assert {r.correlation_id for r in rows} == {"request-A"}
        assert rows[-1].workflow == "editor"
        assert getattr(rows[0], f"{kind.value}_id") == iid
        assert "secret-title-canary" not in str([r.decisions for r in rows])
        field = rows[1].decisions[0]
        assert field["field"] == "title" and field["previous_source"] == "metron_api"
        assert field["locked"] and not field["value_changed"]
        assert rows[-1].decisions[0]["intentionally_cleared"]
        assert "secret-title-canary" not in str(logs)
        assert len([r for r in logs if r["event"] == "metadata_changes_committed"]) == 3
        model = {Kind.ISSUE: Issue, Kind.SERIES: Series, Kind.STORY_ARC: StoryArc}[kind]
        await db.execute(delete(model).where(model.id == iid))
        assert not (await db.scalars(select(MetadataChange))).all()


async def test_journal_retention_and_sanitized_summary(identity_probe_db):
    from pullbox.models.metadata_baseline import MetadataChange
    from pullbox.services.metadata_journal import RETENTION_KEY, journal_evidence, prune_journal

    _, factory, _ = identity_probe_db
    sid = await seed(factory)
    async with factory.begin() as db:
        for rev in range(3):
            await save_metadata_baselines(
                db, [MetadataBaselineWrite(sid, snapshot(title=f"private-{rev}"), rev)]
            )
        rows = list(await db.scalars(select(MetadataChange).order_by(MetadataChange.id)))
        rows[0].created_at = datetime.now(UTC) - timedelta(days=31)
        rows[1].created_at = datetime.now(UTC) - timedelta(days=8)
        rows[2].decisions = [
            *rows[2].decisions,
            {
                "field": "title",
                "untrusted": "private-canary",
                "reason": {"raw": "private-canary"},
                "candidates": {"metron_api": 2, "locg": "private-canary", "private-canary": 1},
            },
        ]
        await db.flush()
        assert await prune_journal(db) == 1
        setting = SystemConfig(key=RETENTION_KEY, value="7", value_type="int")
        db.add(setting)
        await db.flush()
        data = await journal_evidence(db)
        assert data["retention_days"] == 7 and len(data["entries"]) == 1
        assert "private-" not in str(data)
        assert data["entries"][0]["decisions"][-1]["candidates"] == {"metron_api": 2}
        assert await prune_journal(db) == 1
        setting.value = "0"
        await db.flush()
        await save_metadata_baselines(
            db, [MetadataBaselineWrite(sid, snapshot(title="disabled"), 3)]
        )
        assert not (await journal_evidence(db))["entries"]
        assert await prune_journal(db) == 1
        assert not (await db.scalars(select(MetadataChange))).all()
