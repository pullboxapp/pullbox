"""Library decisions use disposable evidence, never publish it back to a file."""

import hashlib

import pytest
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile
from pullbox.services import metadata_conflicts as review
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.utilities.job_outcomes import result_url
from tests.integration.metadata_identity.test_archive_metadata_publication import seed_archive
from tests.integration.metadata_identity.test_saved_previews import queue

pytestmark = pytest.mark.asyncio


async def example(factory, tmp_path, *, registered=True, summary="Original"):
    path, fid = await seed_archive(
        factory,
        tmp_path,
        comicinfo="<ComicInfo><Number>50-X</Number><Summary>File summary</Summary></ComicInfo>",
    )
    async with factory.begin() as db:
        file = await db.get(LibraryFile, fid)
        if registered:
            file.file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        iid = file.issue_id
        (await db.get(Issue, iid)).description = summary
    return path, iid


async def analyze(factory):
    async with factory.begin() as db:
        job = await review.CONFLICTS.enqueue(db, 41, "Operator", "Example")
        run = job.id
        assert (
            result_url(job)
            == f"/utilities/reconcile-metadata?conflict_run={run}#metadata-conflicts"
        )
    await queue(factory).dispatch_next()
    async with factory() as db:
        assert await review.CONFLICTS.find(db, 42, run) is None
        snapshot = await review.open_page(db, 41, run)
        assert snapshot.total == 2, (snapshot.job.state, snapshot.job.error_message)
        row = next(r for r in review.receipts(snapshot) if r["target"] > 0)
        return run, snapshot.confirmation(), row


async def decide(factory, run, token, selected, *, owner=41):
    async with factory() as db:
        await review.resolve(db, owner, run, token, selected)
        await db.commit()


@pytest.mark.parametrize("source", ["library", "ComicInfo.xml"])
async def test_review_is_owned_bound_and_library_only(identity_probe_db, tmp_path, source):
    factory = identity_probe_db[1]
    path, iid = await example(factory, tmp_path)
    before = path.read_bytes(), path.stat().st_mtime_ns
    run, token, row = await analyze(factory)
    code = f"{iid}:issue.description:{source}"
    assert row["review"] and code in row["choices"], row
    with pytest.raises(ValueError):
        await decide(factory, run, token, [code], owner=42)
    for invalid in (
        [],
        [code, code],
        [code, f"{iid}:issue.description:MetronInfo.xml"],
        [f"{iid}:issue.title:library"],
    ):
        with pytest.raises(ValueError):
            await decide(factory, run, token, invalid)
    await decide(factory, run, token, [code])
    with pytest.raises(ValueError):
        await decide(factory, run, token, [code])
    async with factory() as db:
        issue = await db.get(Issue, iid)
        assert issue.description == ("Original" if source == "library" else "File summary")
        member = (await issue_editor_state(db, iid)).issues[0]
        assert next(o for o in member.baseline.origins if o.field == "description").user_override
        assert (await review.open_page(db, 41, run, result="applied")).total == 1
    _, _, again = await analyze(factory)
    assert not again["choices"]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("change", ["library", "file", "checksum"])
async def test_stale_decision_never_writes(identity_probe_db, tmp_path, change):
    factory = identity_probe_db[1]
    path, iid = await example(factory, tmp_path)
    run, token, row = await analyze(factory)
    assert row["choices"]
    async with factory.begin() as db:
        if change == "library":
            (await db.get(Issue, iid)).description = "Changed"
        elif change == "checksum":
            (await db.scalar(select(LibraryFile))).file_hash = "a" * 64
        else:
            path.rename(path.with_suffix(".other"))
    with pytest.raises(ValueError):
        await decide(factory, run, token, [f"{iid}:issue.description:ComicInfo.xml"])
    async with factory() as db:
        assert (await db.get(Issue, iid)).description == (
            "Changed" if change == "library" else "Original"
        )
        assert (await review.open_page(db, 41, run, result="applied")).total == 0


async def test_unverified_archive_is_review_only(identity_probe_db, tmp_path):
    factory = identity_probe_db[1]
    await example(factory, tmp_path, registered=False)
    _, _, row = await analyze(factory)
    assert row["review"] and not row["choices"]


async def test_recover_verified_gap_without_publishing_or_copying_siblings(
    identity_probe_db, tmp_path
):
    from tests.api.test_embedded_gap_sync import paired
    from tests.api.test_verified_issue_reconciliation import baseline

    factory = identity_probe_db[1]
    async with paired(factory, tmp_path, comic="<Summary>Missing summary</Summary>") as (
        path,
        _,
        iid,
    ):
        async with factory.begin() as db:
            await baseline(db, iid)
        before = path.read_bytes()
        run, token, row = await analyze(factory)
        selected = f"{iid}:fill:description"
        assert row["ready"] and row["choices"] == [selected], row
        await decide(factory, run, token, [selected])
        async with factory() as db:
            member = (await issue_editor_state(db, iid)).issues[0]
            assert member.values.description == "Missing summary"
            origin = next(o for o in member.baseline.origins if o.field == "description")
            assert origin.embedded_documents == ("ComicInfo.xml",) and not origin.user_override
        assert path.read_bytes() == before


@pytest.mark.parametrize("moved", [True, False])
async def test_handoff_from_refresh_only_includes_successful_records(
    identity_probe_db, tmp_path, moved
):
    import json

    from pullbox.models import Series
    from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJobItem

    factory = identity_probe_db[1]
    _, iid = await example(factory, tmp_path)
    async with factory.begin() as db:
        sid = (await db.get(Issue, iid)).series_id
        source = await queue(factory).create_job(
            db,
            JobType.METADATA_ENRICHMENT,
            "Refresh",
            {"mode": "apply", "owner": 41, "series_id": sid, "targets": [{"id": iid}, {"id": 0}]},
            "Operator",
        )
        source.state = JobState.COMPLETED
        source.total_items = 2
        source.completed_items = 1
        source.skipped_items = 1
        for idx, state in enumerate([ItemState.COMPLETED, ItemState.SKIPPED]):
            db.add(
                UtilityJobItem(
                    id=f"receipt{idx}",
                    job_id=source.id,
                    item_index=idx,
                    operation="apply",
                    state=state,
                    after_state=json.dumps({"target": iid if idx == 0 else 0}),
                )
            )
        run = source.id
    async with factory.begin() as db:
        with pytest.raises(ValueError):
            await review.from_refresh(db, 42, "Other", run)
        job = await review.from_refresh(db, 41, "Operator", run)
        result = job.id
        if moved:
            parent = Series(title="Moved", sort_title="Moved")
            db.add(parent)
            await db.flush()
            (await db.get(Issue, iid)).series_id = parent.id
    await queue(factory).dispatch_next()
    async with factory() as db:
        snapshot = await review.open_page(db, 41, result)
        assert [r["target"] for r in review.receipts(snapshot)] == [iid]
        record = review.receipts(snapshot)[0]
        if moved:
            assert "series changed" in record["reason"] and not record["choices"]
        else:
            assert record["choices"]


async def test_unreadable_file_is_a_review_item_not_a_failed_run(identity_probe_db, tmp_path):
    factory = identity_probe_db[1]
    path, _ = await example(factory, tmp_path)
    path.rename(path.with_suffix(".other"))
    _, _, row = await analyze(factory)
    assert row["review"] and row["reason"] and not row["choices"]
    assert str(tmp_path) not in str(row)


async def test_missing_prices_use_edition_storage_and_original_market(identity_probe_db, tmp_path):
    from tests.api.test_embedded_gap_sync import PRICE, paired
    from tests.api.test_verified_issue_reconciliation import baseline

    factory = identity_probe_db[1]
    async with paired(factory, tmp_path, metron=PRICE) as (path, _, iid):
        async with factory.begin() as db:
            await baseline(db, iid)
        before = path.read_bytes()
        run, token, row = await analyze(factory)
        assert row["ready"] and row["fills"][0]["value"] == "3.99 USD", row
        await decide(factory, run, token, [f"{iid}:fill:prices"])
        async with factory() as db:
            member = (await issue_editor_state(db, iid)).issues[0]
            (price,) = member.values.prices
            assert price.country == "US" and price.label() == "3.99 USD"
        assert path.read_bytes() == before


@pytest.mark.parametrize("pick_both", [True, False])
async def test_select_only_reviewed_fields_and_keep_other_disputes_visible(
    identity_probe_db, tmp_path, pick_both
):
    from datetime import date

    factory = identity_probe_db[1]
    path, fid = await seed_archive(
        factory,
        tmp_path,
        comicinfo=(
            "<ComicInfo><Number>50-X</Number><Title>Embedded</Title>"
            "<Year>1994</Year><Month>5</Month><Day>4</Day></ComicInfo>"
        ),
    )
    async with factory.begin() as db:
        file = await db.get(LibraryFile, fid)
        file.file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        iid = file.issue_id
        issue = await db.get(Issue, iid)
        issue.title = "Saved"
        issue.release_date = date(1993, 1, 1)
        issue.store_date = date(1992, 2, 2)
    before = path.read_bytes()
    run, token, row = await analyze(factory)
    selected = [f"{iid}:issue.title:ComicInfo.xml"]
    if pick_both:
        selected.append(f"{iid}:issue.cover_date:ComicInfo.xml")
    assert set(selected) <= set(row["choices"]), row
    await decide(factory, run, token, selected)
    async with factory() as db:
        issue = await db.get(Issue, iid)
        assert issue.title == "Embedded"
        assert issue.release_date == (date(1994, 5, 4) if pick_both else date(1993, 1, 1))
        assert issue.store_date == date(1992, 2, 2)
        (receipt,) = review.receipts(await review.open_page(db, 41, run, result="applied"))
        assert receipt["review"] is not pick_both
        assert receipt["remaining"] == ([] if pick_both else ["Cover date"])
    assert path.read_bytes() == before


async def test_protected_blank_cannot_be_filled_by_conflict_review(identity_probe_db, tmp_path):
    from datetime import UTC, datetime

    from pullbox.core.metadata_identity import MetadataEntityKind
    from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
    from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines

    factory = identity_probe_db[1]
    path, iid = await example(factory, tmp_path, summary=None)
    async with factory.begin() as db:
        member = (await issue_editor_state(db, iid)).issues[0]
        kind = MetadataEntityKind.ISSUE
        blank = FieldOrigin(
            field="description",
            domain=field_domain(kind, "description"),
            observed_at=datetime.now(UTC),
            user_override=True,
        )
        snapshot = MetadataSnapshot(
            entity_kind=kind, identities=member.identities, values=member.values, origins=(blank,)
        )
        await save_metadata_baselines(db, [MetadataBaselineWrite(iid, snapshot)])
    before = path.read_bytes()
    run, token, row = await analyze(factory)
    assert not row["choices"] and not row["ready"]
    with pytest.raises(ValueError):
        await decide(factory, run, token, [f"{iid}:issue.description:ComicInfo.xml"])
    async with factory() as db:
        assert (await db.get(Issue, iid)).description is None
    assert path.read_bytes() == before


async def test_cancelled_comparison_cannot_authorize_decisions(identity_probe_db, tmp_path):
    factory = identity_probe_db[1]
    path, _ = await example(factory, tmp_path)
    before = path.read_bytes()
    manager = queue(factory)
    async with factory.begin() as db:
        job = await review.CONFLICTS.enqueue(db, 41, "Operator")
        run = job.id
    async with factory.begin() as db:
        await manager.cancel_job(db, run)
    await manager.dispatch_next()
    async with factory() as db:
        view = await review.open_page(db, 41, run)
        assert not view.digest and not view.rows
    assert path.read_bytes() == before


async def test_bad_series_json_and_changed_issue_remain_independent(
    identity_probe_db, tmp_path, monkeypatch
):
    factory = identity_probe_db[1]
    path, iid = await example(factory, tmp_path)
    sidecar = path.parent / "series.json"
    sidecar.write_bytes(b"{not json")
    before = path.read_bytes(), sidecar.read_bytes()
    run, token, row = await analyze(factory)
    assert row["choices"]
    async with factory() as db:
        view = await review.open_page(db, 41, run, result="review")
        series = next(r for r in review.receipts(view) if r["target"] < 0)
        assert series["reason"] and not series["choices"]
        assert str(tmp_path) not in str(series)
    with pytest.raises(ValueError):
        async with factory() as db:
            await review.resolve(
                db, 41, run, token, [f"{iid}:issue.description:library"], result="review"
            )

    async def fail(*args, **kwargs):
        raise AssertionError("Reopening a saved comparison must not rescan files.")

    monkeypatch.setattr(review, "prepare_series_sidecar", fail)
    monkeypatch.setattr(review, "prepare_file_metadata", fail)
    async with factory() as db:
        assert len(review.receipts(await review.open_page(db, 41, run))) == 2
    assert before == (path.read_bytes(), sidecar.read_bytes())
