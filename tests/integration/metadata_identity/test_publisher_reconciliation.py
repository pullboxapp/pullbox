"""Reconcile only approved publisher spellings and matching baselines."""

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.models import Imprint, Issue, Publisher, StoryArc
from pullbox.models.metadata_baseline import SeriesMetadataBaseline
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.services import publisher_reconciliation as reconcile
from pullbox.services.metadata_baselines import load_metadata_baseline
from tests.fixtures.publisher_reconciliation import entry


async def test_reassign_only_selected_and_preserve_origins(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        source, target = Publisher(name="Marvel"), Publisher(name="Marvel Comics")
        db.add_all([source, target])
        await db.flush()
        series = await entry(db, source, "Series")
        arc = await entry(db, source, "Arc", arc=True)
        protected = await entry(db, source, "Locked", arc=True, locked=True)
        db.add(StoryArc(name="No baseline", publisher_id=source.id))
        await db.flush()
        before = await load_metadata_baseline(db, Kind.STORY_ARC, arc.id)
        plan = await reconcile.preview(db)
        assert plan.ready == 2 and len(plan.held) == 2
        assert arc.publisher_id == source.id
        assert await reconcile.apply(db, 3, plan.confirmation(3), [f"arc:{arc.id}"]) == 1
        await db.refresh(arc)
        assert (arc.publisher_id, arc.revision) == (target.id, 2)
        after = await load_metadata_baseline(db, Kind.STORY_ARC, arc.id)
        assert after.revision == before.revision + 1
        assert after.snapshot.origins == before.snapshot.origins
        assert after.snapshot.values.publisher == "Marvel Comics"
        assert (await reconcile.preview(db)).ready == 1
        await db.refresh(protected)
        await db.refresh(series)
        assert protected.publisher_id == series.publisher_id == source.id
        assert source.name == "Marvel"
        with pytest.raises(ValueError):
            await reconcile.apply(db, 3, plan.confirmation(3), [f"series:{source.id}"])


async def test_in_place_rename_is_indivisible(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        source = Publisher(name="TKO", comicvine_id=8805)
        other = Publisher(name="Zenescope")
        db.add_all([source, other])
        await db.flush()
        work = await entry(db, source, "Black Mass Rising")
        await entry(db, source, "Other", arc=True)
        await entry(db, other, "Locked", locked=True)
        await entry(db, other, "Unlocked")
        plan = await reconcile.preview(db)
        assert plan.ready == 2 and not plan.held
        assert [c.source for c in plan.spellings] == ["Zenescope"]
        key = f"rename:{source.id}"
        token = plan.confirmation(7)
        for user, selection in [(8, [key]), (7, []), (7, [key, key]), (7, [f"rename:{other.id}"])]:
            with pytest.raises(ValueError):
                await reconcile.apply(db, user, token, selection)
        assert await reconcile.apply(db, 7, token, [key]) == 2
        await db.refresh(source)
        await db.refresh(other)
        assert (source.name, source.comicvine_id) == ("TKO Studios", 8805)
        saved = await load_metadata_baseline(db, Kind.SERIES, work.id)
        assert saved.snapshot.values.publisher == "TKO Studios"
        assert other.name == "Zenescope"
        assert not (await reconcile.preview(db)).ready


async def test_shared_spelling_requires_separate_consent_and_preserves_locks(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        owner = Publisher(name="Marvel", comicvine_id=31)
        other = Publisher(name="Image")
        db.add_all([owner, other])
        await db.flush()
        series = await entry(db, owner, "Locked series", locked=True)
        arc = await entry(db, owner, "Locked arc", locked=True, arc=True)
        await entry(db, owner, "Unlocked")
        await entry(db, other, "Regular")
        plan = await reconcile.preview(db)
        assert plan.ready == 1 and not plan.held
        (rename,) = plan.spellings
        assert len(rename.records) == 3 and len(rename.locked) == 2
        before = [await load_metadata_baseline(db, r.kind, r.id) for r in rename.records]
        code, token = rename.code, plan.confirmation(4)
        for selected, consent in [
            ([code], None),
            ([code], "another"),
            ([plan.changes[0].code], code),
            ([code, plan.changes[0].code], code),
        ]:
            with pytest.raises(ValueError):
                await reconcile.apply(db, 4, token, selected, confirmed_spelling=consent)
        assert await reconcile.apply(db, 4, token, [code], confirmed_spelling=code) == 3
        await db.refresh(owner)
        assert (owner.name, owner.comicvine_id) == ("Marvel Comics", 31)
        assert series.publisher_id == arc.publisher_id == owner.id
        for record, saved in zip(rename.records, before, strict=True):
            after = await load_metadata_baseline(db, record.kind, record.id)
            assert after.snapshot == saved.snapshot.model_copy(
                update={
                    "values": saved.snapshot.values.model_copy(update={"publisher": owner.name})
                }
            )
        assert not (await reconcile.preview(db)).spellings
        with pytest.raises(ValueError):
            await reconcile.apply(db, 4, token, [code], confirmed_spelling=code)


async def test_lock_cannot_hide_changed_identity_or_new_reference(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        owner = Publisher(name="Image")
        db.add(owner)
        await db.flush()
        locked = await entry(db, owner, "Protected", locked=True)
        plan = await reconcile.preview(db)
        (rename,) = plan.spellings
        await entry(db, owner, "Added after preview")
        with pytest.raises(ValueError):
            await reconcile.apply(
                db, 1, plan.confirmation(1), [rename.code], confirmed_spelling=rename.code
            )
        db.add(
            SeriesExternalIdentity(
                series_id=locked.id,
                external_id="13",
                identity_namespace="comicvine",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        await db.flush()
        blocked = await reconcile.preview(db)
        assert not blocked.spellings and not blocked.ready and len(blocked.held) == 2
        assert any("provider links" in t.reason for t in blocked.held)


async def test_changed_provider_link_requires_review(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        publisher = Publisher(name="TKO")
        db.add(publisher)
        await db.flush()
        series = await entry(db, publisher, "Linked")
        token = (await reconcile.preview(db)).confirmation(1)
        choice = f"rename:{publisher.id}"
        db.add(
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace="comicvine",
                external_id="123",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        await db.flush()
        with pytest.raises(ValueError):
            await reconcile.apply(db, 1, token, [choice])
        await db.refresh(publisher)
        assert publisher.name == "TKO"
        updated = await reconcile.preview(db)
        assert not updated.ready and "provider" in updated.held[0].reason


async def test_identity_imprint_and_edited_values_fail_closed(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        legacy = Publisher(name="DC", comicvine_id=333)
        image = Publisher(name="Image")
        db.add_all(
            [
                legacy,
                image,
                Publisher(name="DC Comics", comicvine_id=10),
                Publisher(name="Image Comics"),
            ]
        )
        await db.flush()
        await entry(db, legacy, "ID mismatch")
        await entry(db, image, "Changed", value="Other")
        series = await entry(db, image, "Has issue imprint")
        imprint = Imprint(publisher_id=image.id, name="Test")
        db.add(imprint)
        await db.flush()
        db.add(
            Issue(
                series_id=series.id,
                issue_number=1,
                imprint_id=imprint.id,
                indicia_publisher="Independent",
            )
        )
        await db.flush()
        plan = await reconcile.preview(db)
        assert not plan.ready and len(plan.held) == 3


async def test_stale_preview_and_late_failure_cannot_partially_apply(
    identity_probe_db, monkeypatch
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        source = Publisher(name="Zenescope")
        db.add(source)
        await db.flush()
        target = await entry(db, source, "Grimm Tales of Terror")
        token = (await reconcile.preview(db)).confirmation(1)
        selection = [f"rename:{source.id}"]
        baseline = await db.scalar(
            select(SeriesMetadataBaseline).where(SeriesMetadataBaseline.series_id == target.id)
        )
        baseline.revision += 1
        await db.flush()
        with pytest.raises(ValueError):
            await reconcile.apply(db, 1, token, selection)

        async def fail(*args, **kwargs):
            raise ValueError("late error")

        monkeypatch.setattr(reconcile, "save_metadata_baselines", fail)
        token = (await reconcile.preview(db)).confirmation(1)
        with pytest.raises(ValueError, match="late error"):
            await reconcile.apply(db, 1, token, selection)
        await db.refresh(source)
        assert source.name == "Zenescope"
