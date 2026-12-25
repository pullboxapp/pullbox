"""Series sync uses independent catalog evidence, never just a shared number."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from pullbox.models import Issue, IssueAppearance, IssueUniverse, Series
from pullbox.models.creator import IssueCreator
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.locg import CatalogPage, Publication
from pullbox.schemas.issue_metadata_links import IssueRefreshRead
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.schemas.metadata_issue_universes import IssueUniverseEntry
from pullbox.services.locg_cache import LocgStore
from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
from pullbox.services.metadata_series_refresh import refresh_series_catalog_from_sources
from pullbox.services.series_issue_linking import (
    SeriesIssueCheck,
    library_members,
    link_existing_issues,
)
from tests.integration.metadata_identity.test_issue_refresh import IssueAdapter, reader
from tests.integration.metadata_identity.test_series_adoption import (  # noqa: F401
    bundle,
    configured_sources,
)
from tests.integration.metadata_identity.test_series_refresh import (
    RefreshAdapter,
    refresh_registry,
    seed,
)


async def test_issue_refresh_persists_rosters_and_credits(identity_probe_db):
    _, factory, _ = identity_probe_db
    _, iid, original = await seed(factory)
    profile = original.issues[0].model_copy(
        update={
            "list_choices": {
                "characters": ("Clark Kent",),
                "teams": ("Justice League",),
                "locations": ("Smallville",),
            },
            "resource_ids": {"characters": ("93",)},
            "universe_choices": (IssueUniverseEntry(name="Earth", designation="0001"),),
            "credits": (MetadataCredit(name="Test Creator", role="Writer"),),
        }
    )
    async with factory() as db:
        await refresh_issue_from_sources(
            db, iid, registry=reader(IssueAdapter(profile)), gcd_api_enabled=False
        )
        await db.commit()
    async with factory() as db:
        rows = {
            r.kind: r
            for r in await db.scalars(
                select(IssueAppearance).where(IssueAppearance.issue_id == iid)
            )
        }
        assert set(rows) == {"characters", "teams", "locations"}
        assert (rows["characters"].source, rows["characters"].resource_id) == ("metron_api", "93")
        universe = await db.scalar(select(IssueUniverse).where(IssueUniverse.issue_id == iid))
        assert (universe.name, universe.designation) == ("Earth", "0001")
        assert (
            await db.scalar(select(IssueCreator.role).where(IssueCreator.issue_id == iid))
            == "writer"
        )


async def superman(factory, count=28, *, age=0):
    data = bundle(numbers=tuple(str(i) for i in range(1, count + 1)))
    data.series.title = "Absolute Superman"
    async with factory.begin() as db:
        series = Series(
            title=data.series.title,
            sort_title="absolute superman",
            issue_count=count,
            metadata_source="locg",
        )
        db.add(series)
        await db.flush()
        sid = series.id
        attrs = dict(verification_state="verified", evidence_kind="user_selection")
        for ns, eid in (("locg", "178013"), ("metron", "42")):
            db.add(
                SeriesExternalIdentity(
                    series_id=sid, identity_namespace=ns, external_id=eid, **attrs
                )
            )
        for n, row in enumerate(data.issues, 1):
            row.store_date = date(2024, 11, 6) + timedelta(days=28 * (n - 1))
            issue = Issue(
                series_id=sid, issue_number=n, issue_number_text=str(n), metadata_source="locg"
            )
            db.add(issue)
            await db.flush()
            db.add(
                IssueExternalIdentity(
                    issue_id=issue.id, identity_namespace="locg", external_id=str(5000 + n), **attrs
                )
            )
    store = LocgStore(factory, now=lambda: datetime.now(UTC) - timedelta(hours=age))
    await store.save_page(
        CatalogPage(
            series_id=178013,
            offset=0,
            total=count,
            items=tuple(
                Publication(id=5000 + n, title=f"Absolute Superman #{n}", store_date=row.store_date)
                for n, row in enumerate(data.issues, 1)
            ),
        ),
        "first",
    )
    return sid, data


@pytest.mark.parametrize(
    "series,number,clears", [("2999", "1 (688)", True), ("22", "1", False), ("2999", "2", False)]
)
async def test_old_local_miss_requires_current_api_proof(identity_probe_db, series, number, clears):
    import httpx

    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.schemas.series_metadata_links import LookupFailure
    from pullbox.services import series_provider_sync as sync
    from tests.integration.metadata_identity.test_gcd_variants import reader as gcd_reader
    from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
    from tests.unit.test_gcd_api_v2 import issue_row

    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    payload = {**issue_row(9000, number), "series": {"id": int(series)}}
    registry = gcd_reader(factory, lambda _: httpx.Response(200, json=payload))
    await registry.issue(MetadataSource.GCD_API_V2, "9000")
    async with factory.begin() as db:
        sid = (await db.get(Issue, iid)).series_id
        await sync.enqueue(db, sid, "test", linked=True, before=None)
        await db.flush()
        row = await sync._row(db, sid)
        work = sync._Work.model_validate(row.payload)
        work.progress.phase = "finished"
        work.record(
            iid,
            [
                LookupFailure(
                    issue_id=iid,
                    number="1",
                    provider="GCD Local",
                    code="not_found",
                    message="Missing",
                )
            ],
        )
        sync._save(row, work)
    async with factory() as db:
        result = await sync.status(db, sid)
        assert result.review == (0 if clears else 1)
        assert result.examples == ([] if clears else ["1"])
        assert bool(result.failures) is not clears


@pytest.mark.parametrize("legacy", [False, True])
async def test_only_resolved_locg_reviews_disappear_from_completed_status(
    identity_probe_db, legacy
):
    from pullbox.services import series_provider_sync as sync

    _, factory, _ = identity_probe_db
    sid, _ = await superman(factory, 2)
    async with factory.begin() as db:
        members = await library_members(db, sid)
        await sync.enqueue(db, sid, "test", linked=True, before=None)
        await db.flush()
        row = await sync._row(db, sid)
        work = sync._Work.model_validate(row.payload)
        work.progress.phase = "finished"
        work.notice("Unrelated provider warning.")
        work.notice("LOCG: 2 unconfirmed (#1, #2). Use Link provider on each issue to review.")
        if not legacy:
            work.locg_reviews = [(m.id, m.number, str(5000 + i)) for i, m in enumerate(members, 1)]
        second = await db.scalar(
            select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == members[1].id)
        )
        second.external_id = "9999"
        sync._save(row, work)
    async with factory.begin() as db:
        result = await sync.status(db, sid)
        assert result.notices == ["Unrelated provider warning."]
        assert [(m.source, m.number, m.external_id, m.linked_id) for m in result.matches] == [
            ("locg", "2", None if legacy else "5002", "9999")
        ]
        second = await db.scalar(
            select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == members[1].id)
        )
        second.external_id = "5002"
    async with factory() as db:
        result = await sync.status(db, sid)
        assert result.notices == ["Unrelated provider warning."]
        assert not result.matches
        assert (await sync._row(db, sid)).payload["progress"]["notices"][1].startswith("LOCG: 2")


@pytest.mark.parametrize(
    ("source", "namespace"),
    [
        ("metron_api", "metron"),
        ("comicvine_local", "comicvine"),
        ("comicvine_api", "comicvine"),
        ("gcd_api_v2", "gcd"),
        ("gcd_local", "gcd"),
    ],
)
async def test_catalog_matches_require_the_same_parent_issue_and_verified_id(
    identity_probe_db, source, namespace
):
    from pullbox.schemas.series_metadata_links import ProviderMatch
    from pullbox.services import series_provider_sync as sync
    from pullbox.ui.metadata_job_details import metadata_exceptions
    from pullbox.utilities.models import UtilityJob

    _, factory, _ = identity_probe_db
    sid, _ = await superman(factory, 2)
    attrs = dict(verification_state="verified", evidence_kind="user_selection")
    async with factory.begin() as db:
        if namespace != "metron":
            db.add(
                SeriesExternalIdentity(
                    series_id=sid, identity_namespace=namespace, external_id="42", **attrs
                )
            )
            await db.flush()
        members = await library_members(db, sid)
        await sync.enqueue(db, sid, "test", linked=False, before=None)
        await db.flush()
        row = await sync._row(db, sid)
        work = sync._Work.model_validate(row.payload)
        work.progress.phase = "finished"
        work.notice("Other warning")
        work.progress.matches = [
            ProviderMatch(issue_id=m.id, number=m.number, source=source, external_id=str(100 + i))
            for i, m in enumerate(members)
        ]
        await sync._checkpoint(db, row, work)
        db.add(
            IssueExternalIdentity(
                issue_id=members[0].id, identity_namespace=namespace, external_id="100", **attrs
            )
        )
        db.add(
            IssueExternalIdentity(
                issue_id=members[1].id, identity_namespace=namespace, external_id="200", **attrs
            )
        )
    async with factory.begin() as db:
        progress = await sync.status(db, sid)
        assert progress.notices == ["Other warning"]
        assert [(r.number, r.external_id, r.linked_id) for r in progress.matches] == [
            ("2", "101", "200")
        ]
        assert len((await sync._row(db, sid)).payload["progress"]["matches"]) == 2
        job = await db.get(UtilityJob, progress.run_id)
        panel = await metadata_exceptions(db, job)
        assert panel["matches"] and len(panel["rows"]) == 3
        parent = await db.scalar(
            select(SeriesExternalIdentity).where(
                SeriesExternalIdentity.identity_namespace == namespace
            )
        )
        parent.external_id = "43"
    async with factory() as db:
        assert not (await sync.status(db, sid)).matches
        archived = await metadata_exceptions(db, await db.get(UtilityJob, progress.run_id))
        assert not archived["matches"] and archived["rows"] == panel["rows"]


async def test_old_truncated_notices_recover_gcd_candidates_without_refresh(
    identity_probe_db, monkeypatch
):
    from pullbox.services import series_provider_sync as sync
    from pullbox.services import series_sync_notices as notices
    from pullbox.ui.metadata_job_details import metadata_exceptions
    from pullbox.utilities.models import UtilityJob

    _, factory, _ = identity_probe_db
    sid, _ = await superman(factory, 7)
    attrs = dict(verification_state="verified", evidence_kind="user_selection")
    catalog = {str(n): str(100 + n) for n in range(1, 8)}

    async def local_only(db, parent):
        assert parent == "44"
        return catalog

    monkeypatch.setattr(notices, "_local_gcd_numbers", local_only)
    async with factory.begin() as db:
        db.add(
            SeriesExternalIdentity(
                series_id=sid, identity_namespace="gcd", external_id="44", **attrs
            )
        )
        await db.flush()
        members = await library_members(db, sid)
        await sync.enqueue(db, sid, "test", linked=False, before=None)
        await db.flush()
        row = await sync._row(db, sid)
        work = sync._Work.model_validate(row.payload)
        work.progress.phase = "finished"
        for n, label in [(1, "Metron"), (2, "GCD Local"), (3, "GCD Local")]:
            work.notice(
                f"Issue #{n} was not linked to {label} issue ID {100 + n}. "
                "No shared issue ID was available. Open the issue and choose "
                "Link provider under Metadata Sources to compare them."
            )
            db.add(
                IssueExternalIdentity(
                    issue_id=members[n - 1].id,
                    identity_namespace="metron" if n == 1 else "gcd",
                    external_id=str(100 + n),
                    **attrs,
                )
            )
        db.add(
            IssueExternalIdentity(
                issue_id=members[0].id, identity_namespace="gcd", external_id="101", **attrs
            )
        )
        work.notice("4 more provider matches could not be verified.")
        sync._save(row, work)
        job = await db.get(UtilityJob, work.progress.run_id)
        job.state = "COMPLETED"
        job.warning_count = 4
        job.config = json.dumps(
            {"series_id": sid, "phase": "finished", "status_message": "Completed with notices."}
        )
    async with factory.begin() as db:
        result = await sync.status(db, sid)
        assert not result.notices
        panel = await metadata_exceptions(db, await db.get(UtilityJob, result.run_id))
        assert panel["matches"] and len(panel["rows"]) == 4
        assert panel["rows"][-1]["message"] == "4 more provider matches could not be verified."
        assert [(m.issue_id, m.number, m.external_id) for m in result.matches] == [
            (m.id, m.number, catalog[m.number]) for m in members[3:]
        ]
        db.add(
            IssueExternalIdentity(
                issue_id=members[3].id, identity_namespace="gcd", external_id="104", **attrs
            )
        )
    async with factory() as db:
        assert len((await sync.status(db, sid)).matches) == 3
        catalog["2"] = "999"
        stale = await sync.status(db, sid)
        assert not stale.matches and "Refresh metadata" in stale.notices[0]


async def test_completed_standalone_notice_tracks_the_current_verified_issue(identity_probe_db):
    from pullbox.core.metadata_identity_events import prepare_identity_event
    from pullbox.models.issue import IssueType
    from pullbox.models.series import SeriesType
    from pullbox.providers.metadata.locg import SeriesHit
    from pullbox.services import series_provider_sync as sync
    from pullbox.services.locg_issue_linking import catalog_request

    _, factory, _ = identity_probe_db
    sid, _ = await superman(factory, 1, age=25)
    notice = (
        "LOCG: a standalone publication needs a single verified issue. "
        "Review the issue link under Metadata Sources."
    )
    mismatch = "LOCG: a verified issue is missing or renumbered. Review the issue links."
    async with factory.begin() as db:
        series = await db.get(Series, sid)
        series.series_type = SeriesType.ONE_SHOT
        issue = await db.scalar(select(Issue).where(Issue.series_id == sid))
        child = await db.scalar(
            select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == issue.id)
        )
        child.verification_state = "stale"
        await sync.enqueue(db, sid, "test", linked=True, before=None)
        await db.flush()
        row = await sync._row(db, sid)
        work = sync._Work.model_validate(row.payload)
        work.progress.phase = "finished"
        work.notice(notice)
        work.notice(mismatch)
        sync._save(row, work)

        async def notices():
            await db.flush()
            return (await sync.status(db, sid)).notices

        def evidence(parent):
            hit = SeriesHit(id=parent, title=series.title)
            request = catalog_request(hit, issue.id, 5001, "a" * 64)
            return prepare_identity_event(request).request_json

        child.evidence_locator = evidence(178013)
        assert await notices() == [notice, mismatch]
        child.verification_state = "verified"
        for invalid in (None, "malformed", evidence(999999)):
            child.evidence_locator = invalid
            assert await notices() == [notice, mismatch]
        child.evidence_locator = evidence(178013)
        parent = await db.scalar(
            select(SeriesExternalIdentity).where(
                SeriesExternalIdentity.series_id == sid,
                SeriesExternalIdentity.identity_namespace == "locg",
            )
        )
        parent.verification_state = "stale"
        assert await notices() == [notice, mismatch]
        parent.verification_state = "verified"
        for kind in SeriesType:
            series.series_type = kind
            expected = [notice, mismatch] if kind == SeriesType.STANDARD else [mismatch]
            assert await notices() == expected, kind

        series.series_type = SeriesType.STANDARD
        issue.issue_type = IssueType.OMNIBUS
        assert await notices() == [mismatch]
        series.series_type = SeriesType.ONE_SHOT
        child.external_id = "9999"
        assert await notices() == [notice, mismatch]
        child.external_id = "5001"
        db.add(Issue(series_id=sid, issue_number=2, issue_number_text="2"))
        assert await notices() == [notice, mismatch]
        assert row.payload["progress"]["notices"] == [notice, mismatch]


@pytest.mark.parametrize("age,expected", [(0, 2), (25, 0)])
async def test_link_uses_verified_fresh_locg_date_not_number(
    identity_probe_db, age, expected, monkeypatch
):
    from pullbox.config import get_settings

    monkeypatch.setattr(
        "pullbox.config.get_settings",
        lambda: get_settings().model_copy(update={"metadata_locg_experimental_enabled": True}),
    )
    _, factory, _ = identity_probe_db
    sid, data = await superman(factory, 3, age=age)
    data.issues[1].store_date = date(2020, 1, 1)
    async with factory.begin() as db:
        members = await library_members(db, sid)
        summary, matches = await link_existing_issues(db, sid, SeriesIssueCheck(members, data))
        assert summary.linked == len(matches) == expected
        assert "2" in summary.examples


async def test_upc_from_locg_comparison_is_bound_to_both_current_links_and_exact_number(
    identity_probe_db, monkeypatch
):
    from pullbox.config import get_settings
    from pullbox.models.metadata_identity import IssueProviderObservation

    monkeypatch.setattr(
        "pullbox.config.get_settings",
        lambda: get_settings().model_copy(update={"metadata_locg_experimental_enabled": True}),
    )
    _, factory, _ = identity_probe_db
    sid, data = await superman(factory, 7, age=25)
    async with factory.begin() as db:
        parent = await db.scalar(
            select(SeriesExternalIdentity).where(
                SeriesExternalIdentity.identity_namespace == "locg"
            )
        )
        children = await db.scalars(
            select(IssueExternalIdentity).order_by(IssueExternalIdentity.id)
        )
        for n, (child, item) in enumerate(zip(children, data.issues, strict=True), 1):
            item.catalog_upc = f"75960621641300{n}11"
            db.add(
                IssueProviderObservation(
                    source="locg",
                    identity_id=child.id,
                    parent_id=parent.id,
                    identity_revision=child.revision + (n == 2),
                    parent_revision=parent.revision + (n == 3),
                    checked_at=datetime.now(UTC),
                    values_json={
                        "issue_id": "999" if n == 4 else child.external_id,
                        "parent_id": "999" if n == 5 else parent.external_id,
                        "number": "6A" if n == 6 else str(n),
                        "detail": {"upc": item.catalog_upc if n != 7 else item.catalog_upc[:12]},
                    },
                )
            )
    async with factory.begin() as db:
        members = await library_members(db, sid)
        summary, matches = await link_existing_issues(db, sid, SeriesIssueCheck(members, data))
        assert summary.linked == 1
        assert [row.issue_number_text for row in matches.values()] == ["1"]


async def test_absolute_superman_refresh_does_not_require_28_detail_proofs(
    identity_probe_db, monkeypatch
):
    from pullbox.config import get_settings

    monkeypatch.setattr(
        "pullbox.config.get_settings",
        lambda: get_settings().model_copy(update={"metadata_locg_experimental_enabled": True}),
    )
    _, factory, _ = identity_probe_db
    sid, data = await superman(factory)
    adapter = RefreshAdapter(data)
    async with factory() as db:
        result = await refresh_series_catalog_from_sources(
            db, sid, registry=refresh_registry(adapter), defer_unverified=True, link_metron_ids=True
        )
        assert not result.created_issue_ids
        assert not result.notices
        await db.commit()
    async with factory() as db:
        rows = list(
            await db.scalars(
                select(IssueExternalIdentity).where(
                    IssueExternalIdentity.identity_namespace == "metron"
                )
            )
        )
        assert len(rows) == 28
        assert len(list(await db.scalars(select(Issue)))) == 28
        assert all(i.store_date for i in await db.scalars(select(Issue)))
    assert not any(call[0] == "issue" for call in adapter.calls)


async def test_pre_upgrade_paused_series_job_is_visible_without_restarting(identity_probe_db):
    from pullbox.models.provider_cache import MetadataProviderCacheEntry
    from pullbox.services import series_provider_sync as sync
    from pullbox.utilities.models import UtilityJob

    _, factory, _ = identity_probe_db
    sid, _, _ = await seed(factory)
    async with factory.begin() as db:
        row = MetadataProviderCacheEntry(
            provider_name="library", cache_kind=sync._KIND, cache_key=str(sid)
        )
        progress = sync.SeriesSyncStatus(run_id="a" * 32, phase="issues", paused=True, total=1)
        work = sync._Work(
            progress=progress,
            owner="local",
            created=(await db.get(Series, sid)).created_at,
            parents=await sync.verified_parents(db, sid),
            linked=False,
        )
        sync._save(row, work)
        row.payload.pop("started")
        row.payload.pop("revision")
        db.add(row)
    await sync.restore_jobs(factory)
    await sync.restore_jobs(factory)
    async with factory.begin() as db:
        job = (await db.scalars(select(UtilityJob))).one()
        assert job.id == progress.run_id and job.state == "PAUSED"
        assert (await sync.status(db, sid)).paused
        await sync.control(db, sid, job.id, "cancel")
    await sync.restore_jobs(factory)
    async with factory() as db:
        assert (await db.scalars(select(UtilityJob))).one().state == "CANCELLED"


@pytest.mark.parametrize("linked", [False, True])
async def test_user_series_run_resumes_without_repeating_work(
    identity_probe_db, monkeypatch, linked
):
    from unittest.mock import AsyncMock, Mock

    from pullbox.services import series_provider_sync as sync

    _, factory, _ = identity_probe_db
    sid, _, data = await seed(factory, count=3)
    artwork = AsyncMock()
    artwork.queue_added.return_value = 0
    manager = Mock()
    seen = []

    async def details(db, iid, *, cache_first, **kwargs):
        assert cache_first == linked
        seen.append(iid)
        if len(seen) == 2:
            raise ValueError("review this provider link")
        return IssueRefreshRead(issue_id=iid, outcomes=[])

    async def catalog(db, series_id, **kwargs):
        assert kwargs["cache_first"] and series_id == sid
        return await refresh_series_catalog_from_sources(
            db, sid, registry=refresh_registry(RefreshAdapter(data)), **kwargs
        )

    monkeypatch.setattr(sync, "refresh_issue_from_sources", details)
    monkeypatch.setattr(sync, "refresh_series_catalog_from_sources", catalog)
    queue = sync.SeriesSyncQueue(factory, manager, artwork, None)
    async with factory.begin() as db:
        await sync.enqueue(db, sid, "local", linked=linked, before=None)
    if linked:
        await queue.step(sid)
    await queue.step(sid)
    async with factory.begin() as db:
        status = await sync.status(db, sid)
        assert status.done == 1 and status.total == 3
        await sync.control(db, sid, status.run_id, "pause")
    second = sync.SeriesSyncQueue(factory, manager, artwork, None)
    await second.step(sid)
    assert len(seen) == 1
    async with factory.begin() as db:
        await sync.control(db, sid, status.run_id, "resume")
    for _ in range(5):
        await second.step(sid)
    assert len(set(seen)) == len(seen) == 3
    artwork.queue_added.assert_awaited_once_with(sid)
    async with factory() as db:
        result = await sync.status(db, sid)
        assert result.done == 3 and result.review == 1 and result.phase == "finished"
        assert result.examples == ["2"]


async def test_comicvine_then_metron_rechecks_native_ids_in_the_same_transaction(
    identity_probe_db, monkeypatch
):
    from dataclasses import replace

    from pullbox.config import get_settings
    from pullbox.core.metadata_identity import MetadataSource as Source
    from pullbox.schemas.metadata_sources import SourceCapability
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_discovery import registration, runtime

    monkeypatch.setattr(
        "pullbox.config.get_settings",
        lambda: get_settings().model_copy(update={"metadata_locg_experimental_enabled": True}),
    )
    _, factory, _ = identity_probe_db
    sid, metron = await superman(factory, 3)
    async with factory.begin() as db:
        (await db.get(Series, sid)).comicvine_id = 500
        db.add(
            SeriesExternalIdentity(
                series_id=sid,
                identity_namespace="comicvine",
                external_id="500",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
    cv = Source.COMICVINE_API
    native = dict(source=cv, identity_namespace=cv.identity_namespace)
    first = replace(
        metron,
        series=metron.series.model_copy(update=dict(**native, external_id="500", issue_count=2)),
        issues=tuple(
            row.model_copy(
                update=dict(**native, series_external_id="500", external_id=str(200 + i))
            )
            for i, row in enumerate(metron.issues[:2])
        ),
        catalog_total=2,
    )
    adapters = {cv: RefreshAdapter(first), Source.METRON_API: RefreshAdapter(metron)}
    for source, adapter in adapters.items():
        adapter.source = source
    registry = MetadataSourceRegistry(
        [runtime(source, revision=1, priority=i) for i, source in enumerate(adapters, 1)],
        factories={
            source: registration(adapter, capabilities=list(SourceCapability))
            for source, adapter in adapters.items()
        },
    )
    async with factory() as db:
        result = await refresh_series_catalog_from_sources(
            db, sid, registry=registry, defer_unverified=True, link_metron_ids=True
        )
        assert not result.created_issue_ids and not result.notices
        await db.commit()
        records = list(await db.scalars(select(IssueExternalIdentity)))
        assert len(records) == 8


async def test_cancel_during_lookup_rolls_back_result_and_quota_wait_preserves_cursor(
    identity_probe_db, monkeypatch
):
    from unittest.mock import AsyncMock, Mock

    from pullbox.services import series_provider_sync as sync

    _, factory, _ = identity_probe_db
    sid, iid, _ = await seed(factory)
    artwork = AsyncMock()
    artwork.queue_added.return_value = 0
    queue = sync.SeriesSyncQueue(factory, Mock(), artwork, None)
    async with factory.begin() as db:
        await sync.enqueue(db, sid, "local", linked=False, before=None)

    async def cancel(db, issue_id, **kwargs):
        await db.rollback()
        async with factory.begin() as other:
            initial = await sync.status(other, sid)
            await sync.control(other, sid, initial.run_id, "cancel")
        issue = await db.get(Issue, issue_id)
        issue.title = "Cancelled"
        return IssueRefreshRead(issue_id=issue_id, outcomes=[])

    monkeypatch.setattr(sync, "refresh_issue_from_sources", cancel)
    await queue.step(sid)
    async with factory.begin() as db:
        assert (await sync.status(db, sid)).phase == "cancelled"
        assert (await db.get(Issue, iid)).title == "Original issue title"
        await sync.enqueue(db, sid, "local", linked=False, before=None)
    attempts = AsyncMock(side_effect=sync.ProviderWaitError(60))
    monkeypatch.setattr(sync, "refresh_issue_from_sources", attempts)
    await queue.step(sid)
    await queue.step(sid)
    attempts.assert_awaited_once()
    artwork.queue_added.assert_not_awaited()
    async with factory() as db:
        state = await sync.status(db, sid)
        assert state.waiting and state.done == state.review == 0
        from pullbox.utilities.job_queue_dispatch_start import load_next_dispatch_candidate
        from pullbox.utilities.models import UtilityJob

        waiting = await db.get(UtilityJob, state.run_id)
        assert waiting.state == "RUNNING"
        assert "rate limit" in waiting.sync_fields["status_message"]
        db.add(UtilityJob(id="file-job", display_name="File job", job_type="file_convert"))
        await db.flush()
        assert (await load_next_dispatch_candidate(db)).id == "file-job"


async def test_large_unverified_overlap_keeps_verified_issue_and_defers_unproven_numbers(
    identity_probe_db, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.services import series_provider_sync as sync

    _, factory, _ = identity_probe_db
    sid, data = await superman(factory, 28, age=25)
    async with factory.begin() as db:
        first = await db.scalar(select(Issue).order_by(Issue.id))
        db.add(
            IssueExternalIdentity(
                issue_id=first.id,
                identity_namespace="metron",
                external_id=data.issues[0].external_id,
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
    adapter = RefreshAdapter(data)

    async def catalog(db, series_id, **kwargs):
        result = await refresh_series_catalog_from_sources(
            db, series_id, registry=refresh_registry(adapter), **kwargs
        )
        assert not result.created_issue_ids
        assert not result.notices
        return result

    monkeypatch.setattr(sync, "refresh_series_catalog_from_sources", catalog)
    queue = sync.SeriesSyncQueue(factory, AsyncMock(), AsyncMock(), None)
    async with factory.begin() as db:
        await sync.enqueue(db, sid, "test", linked=False, before=None, include_catalog=True)
    await queue.step(sid)
    async with factory.begin() as db:
        row = await sync._row(db, sid)
        work = sync._Work.model_validate(row.payload)
        assert work.progress.phase == "issues" and len(work.progress.matches) == 27
        work.progress.phase = "finished"
        sync._save(row, work)
    async with factory() as db:
        result = await sync.status(db, sid)
        assert len(result.notices) == 1 and "LOCG is disabled" in result.notices[0]
        assert all(m.parent_id == "42" for m in result.matches)
        issues = list(await db.scalars(select(Issue).order_by(Issue.id)))
        assert len(issues) == 28 and issues[0].store_date
        assert [(m.issue_id, m.number, m.external_id) for m in result.matches] == [
            (i.id, i.issue_number_text, r.external_id)
            for i, r in zip(issues[1:], data.issues[1:], strict=True)
        ]
        assert all(i.store_date is None for i in issues[1:])
        assert len(list(await db.scalars(select(IssueExternalIdentity)))) == 29
    assert not any(call[0] == "issue" for call in adapter.calls)


async def test_catalog_rate_limit_is_scheduled_without_a_persistent_warning(
    identity_probe_db, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_sources import SourceStatus
    from pullbox.services import series_provider_sync as sync

    _, factory, _ = identity_probe_db
    sid, _, data = await seed(factory)
    adapter = RefreshAdapter(data)
    adapter.profile_failure = SourceStatus.RATE_LIMITED

    async def catalog(db, series_id, **kwargs):
        return await refresh_series_catalog_from_sources(
            db, series_id, registry=refresh_registry(adapter), **kwargs
        )

    monkeypatch.setattr(sync, "refresh_series_catalog_from_sources", catalog)
    queue = sync.SeriesSyncQueue(factory, AsyncMock(), AsyncMock(), None)
    async with factory.begin() as db:
        await sync.enqueue(db, sid, "test", linked=False, before=None, include_catalog=True)
    await queue.step(sid)
    async with factory() as db:
        state = await sync.status(db, sid)
        assert state.phase == "catalog" and state.waiting and not state.paused
        assert state.wait_reason == "Metron rate limit" and not state.notices
    await queue.step(sid)
    assert adapter.calls == [("series", "42")]


async def test_cooldown_skips_only_blocked_source_for_later_issues(identity_probe_db, monkeypatch):
    from unittest.mock import AsyncMock

    from pullbox.core.metadata_identity import MetadataSource as Source
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services import series_provider_sync as sync
    from pullbox.services.metadata_discovery import MetadataSourceError

    _, factory, _ = identity_probe_db
    sid, _, data = await seed(factory, count=2)
    async with factory.begin() as db:
        attrs = dict(
            identity_namespace="comicvine",
            verification_state="verified",
            evidence_kind="user_selection",
        )
        db.add(SeriesExternalIdentity(series_id=sid, external_id="900", **attrs))
        ids = list(
            await db.scalars(select(Issue.id).where(Issue.series_id == sid).order_by(Issue.id))
        )
        for n, iid in enumerate(ids):
            db.add(IssueExternalIdentity(issue_id=iid, external_id=str(800 + n), **attrs))
        await sync.enqueue(db, sid, "operator", linked=False, before=None)

    metron_calls = []
    healthy_calls = []

    async def details(self, external_id, *, validator=None):
        if self.source is Source.METRON_API:
            metron_calls.append(external_id)
            raise MetadataSourceError(SourceStatus.RATE_LIMITED, 600)
        healthy_calls.append(external_id)
        return MetadataFetch(status=SourceStatus.OK, data=self.data)

    async def refresh(db, iid, **kwargs):
        cv = data.issues[ids.index(iid)].model_copy(
            update={
                "source": Source.COMICVINE_API,
                "identity_namespace": Source.COMICVINE_API.identity_namespace,
                "external_id": str(800 + ids.index(iid)),
                "series_external_id": "900",
                "page_count": 44,
            }
        )
        registry = reader(IssueAdapter(data.issues[ids.index(iid)]), IssueAdapter(cv))
        return await refresh_issue_from_sources(db, iid, registry=registry, **kwargs)

    monkeypatch.setattr(IssueAdapter, "issue", details)
    monkeypatch.setattr(sync, "refresh_issue_from_sources", refresh)
    queue = sync.SeriesSyncQueue(factory, AsyncMock(), AsyncMock(), None)
    await queue.step(sid)
    async with factory() as db:
        assert not (await sync.status(db, sid)).waiting
    await queue.step(sid)
    async with factory() as db:
        state = await sync.status(db, sid)
        assert state.waiting and not state.done and not state.review
        assert list(await db.scalars(select(Issue.page_count))) == [44, 44]
    assert healthy_calls == ["800", "801"]
    assert len(metron_calls) == 1

    class Later(datetime):
        offset = 0

        @classmethod
        def now(cls, tz=None):
            return datetime.now(UTC) + timedelta(minutes=cls.offset)

    monkeypatch.setattr(sync, "datetime", Later)
    for index in range(1, 6):
        Later.offset = 11 * index
        await queue.step(sid)
        await queue.step(sid)
        assert len(metron_calls) == 1 + index
        assert healthy_calls == ["800", "801"]
        async with factory() as db:
            state = await sync.status(db, sid)
            assert state.waiting and not state.paused and not state.notices
            assert state.wait_reason == "Metron rate limit"


async def test_repeated_outage_backs_off_per_issue_and_clears_on_resume(
    identity_probe_db, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services import series_provider_sync as sync
    from pullbox.services.metadata_discovery import MetadataSourceError
    from pullbox.utilities.models import UtilityJob

    _, factory, _ = identity_probe_db
    sid, _, data = await seed(factory, count=2)
    async with factory.begin() as db:
        ids = list(
            await db.scalars(select(Issue.id).where(Issue.series_id == sid).order_by(Issue.id))
        )
        run = await sync.enqueue(db, sid, "operator", linked=False, before=None)

    class Later(datetime):
        now_at = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.now_at

    async def refresh(db, iid, **kwargs):
        adapter = IssueAdapter(data.issues[ids.index(iid)])
        return await refresh_issue_from_sources(db, iid, registry=reader(adapter), **kwargs)

    def install(status):
        async def details(self, external_id, *, validator=None):
            if status:
                raise MetadataSourceError(status, 70)
            return MetadataFetch(status=SourceStatus.OK, data=self.data)

        monkeypatch.setattr(IssueAdapter, "issue", details)

    install(SourceStatus.UNAVAILABLE)
    monkeypatch.setattr(sync, "datetime", Later)
    monkeypatch.setattr(sync, "refresh_issue_from_sources", refresh)
    queue = sync.SeriesSyncQueue(factory, AsyncMock(), AsyncMock(), None)
    await queue.step(sid)
    await queue.step(sid)
    for attempt in range(1, 5):
        async with factory() as db:
            work = sync._Work.model_validate((await sync._row(db, sid)).payload)
            assert work.due, (attempt, work.progress, work.deferred)
            assert work.due >= Later.now_at + timedelta(seconds=max(70, 60 * 2 ** (attempt - 1)))
            assert work.progress.paused == (attempt == 4)
            assert not work.progress.notices
            assert sorted(entry.attempts for entry in work.deferred)[0] == 0
            if attempt == 4:
                assert "Metron" in work.progress.pause_error
                assert (await db.get(UtilityJob, run.run_id)).warning_count == 1
                break
            Later.now_at = work.due
        await queue.step(sid)
    install(None)
    async with factory.begin() as db:
        resumed = await sync.control(db, sid, run.run_id, "resume")
        assert not resumed.pause_error and resumed.waiting
    Later.now_at = work.due
    await queue.step(sid)
    await queue.step(sid)
    async with factory() as db:
        state = await sync.status(db, sid)
        assert state.done == 2 and state.phase == "files" and not state.paused
        assert (await db.get(UtilityJob, run.run_id)).warning_count == 0


async def test_series_workers_overlap_without_batch_barriers_or_duplicate_steps(
    identity_probe_db, monkeypatch
):
    import asyncio
    from unittest.mock import AsyncMock

    from pullbox.services import series_provider_sync as sync

    _, factory, _ = identity_probe_db
    ids = []
    async with factory.begin() as db:
        for n in range(3):
            series = Series(title=f"Test {n}", sort_title=f"test {n}", issue_count=1)
            db.add(series)
            await db.flush()
            ids.append(series.id)
            await sync.enqueue(db, series.id, "operator", linked=False, before=None)
    started = {sid: asyncio.Event() for sid in ids}
    release = {sid: asyncio.Event() for sid in ids}
    running = set()
    seen = []
    stopped = []
    queue = sync.SeriesSyncQueue(factory, AsyncMock(), AsyncMock(), None)
    original = queue.step

    async def stalled(sid):
        seen.append(sid)
        running.add(sid)
        started[sid].set()
        try:
            await release[sid].wait()
            await original(sid)
        finally:
            stopped.append(sid)
            running.remove(sid)

    monkeypatch.setattr(queue, "step", stalled)
    queue.start()
    try:
        await asyncio.wait_for(started[ids[0]].wait(), 3)
        await asyncio.wait_for(started[ids[1]].wait(), 1)
        assert seen == ids[:2]
        release[ids[1]].set()
        await asyncio.wait_for(started[ids[2]].wait(), 3)
        assert running == {ids[0], ids[2]}
        assert seen == ids
    finally:
        await queue.close()
    assert not running and sorted(stopped) == ids


@pytest.mark.parametrize("action", ["edit", "pause", "cancel"])
async def test_interrupted_worker_resumes_at_unfinished_issue_and_respects_intervention(
    identity_probe_db, monkeypatch, action
):
    import asyncio
    from unittest.mock import AsyncMock

    from pullbox.services import series_provider_sync as sync
    from pullbox.utilities.models import UtilityJob

    engine, factory, _ = identity_probe_db
    sid, _, bundle = await seed(factory, count=3)
    async with factory.begin() as db:
        ids = list(await db.scalars(select(Issue.id).order_by(Issue.id)))
        await sync.enqueue(db, sid, "operator", linked=False, before=None)
        run_id = (await sync.status(db, sid)).run_id

    release = asyncio.Event()
    adapters = [
        IssueAdapter(
            issue.model_copy(update={"title": f"Updated {index}"}),
            wait=release if index == 2 else None,
        )
        for index, issue in enumerate(bundle.issues, start=1)
    ]

    async def details(db, iid, **kwargs):
        adapter = adapters[ids.index(iid)]
        adapter.session = db
        return await refresh_issue_from_sources(db, iid, registry=reader(adapter), **kwargs)

    monkeypatch.setattr(sync, "refresh_issue_from_sources", details)
    artwork = AsyncMock()
    artwork.queue_added.return_value = 0
    worker = sync.SeriesSyncQueue(factory, AsyncMock(), artwork, None)
    worker.start()
    try:
        await asyncio.wait_for(adapters[1].started.wait(), 8)
    finally:
        await worker.close()
    await engine.dispose()

    async with factory() as db:
        status = await sync.status(db, sid)
        assert status.run_id == run_id and status.done == 1
        assert (await db.get(Issue, ids[0])).title == "Updated 1"
        original = (await db.get(Issue, ids[1])).title
        assert original != "Updated 2"

    # Hold the repeated read open while a second session changes the issue or job.
    adapters[1].started.clear()
    restarted = sync.SeriesSyncQueue(factory, AsyncMock(), artwork, None)
    pending = asyncio.create_task(restarted.step(sid))
    try:
        await asyncio.wait_for(adapters[1].started.wait(), 8)
        async with factory.begin() as db:
            if action == "edit":
                (await db.get(Issue, ids[1])).title = "Operator edit"
            else:
                await sync.control(db, sid, run_id, action)
    finally:
        release.set()
        await pending

    if action == "pause":
        await restarted.step(sid)
        async with factory.begin() as db:
            assert (await db.get(UtilityJob, run_id)).state == "PAUSED"
            assert (await db.get(Issue, ids[1])).title == original
            assert len(adapters[1].calls) == 2
            await sync.control(db, sid, run_id, "resume")
    for _ in range(3):
        await restarted.step(sid)
    async with factory() as db:
        status = await sync.status(db, sid)
        job = await db.get(UtilityJob, run_id)
        assert status.run_id == run_id and status.done == job.completed_items
        assert len(adapters[0].calls) == 1
        second = (await db.get(Issue, ids[1])).title
        if action == "cancel":
            assert job.state == "CANCELLED" and status.done == 1
            assert second == original and not adapters[2].calls
            artwork.queue_added.assert_not_awaited()
        else:
            assert job.state == "COMPLETED" and status.done == 3
            assert status.review == (1 if action == "edit" else 0)
            assert second == ("Operator edit" if action == "edit" else "Updated 2")
            assert (await db.get(Issue, ids[2])).title == "Updated 3"
            artwork.queue_added.assert_awaited_once_with(sid)


async def test_worker_recovers_committed_work_on_start_and_skips_healthy_covers(
    identity_probe_db, monkeypatch
):
    import asyncio
    from unittest.mock import AsyncMock

    from pullbox.services import series_provider_sync as sync

    _, factory, _ = identity_probe_db
    sid, iid, _ = await seed(factory)
    async with factory.begin() as db:
        await sync.enqueue(db, sid, "operator", linked=False, before=None)
    artwork = AsyncMock()
    artwork.queue_added.return_value = 0
    manager = AsyncMock()
    details = AsyncMock(return_value=IssueRefreshRead(issue_id=iid, outcomes=[]))
    monkeypatch.setattr(sync, "refresh_issue_from_sources", details)
    queue = sync.SeriesSyncQueue(factory, manager, artwork, None)
    queue.start()
    try:
        async with asyncio.timeout(8):
            while True:
                async with factory() as db:
                    state = await sync.status(db, sid)
                if state.phase in {"failed", "finished"}:
                    break
                await asyncio.sleep(0.05)
        assert state.phase == "finished" and state.done == 1 and state.review == 0
        assert not state.covers_queued and not state.files_queued
        manager.dispatch_next.assert_not_awaited()
        details.assert_awaited_once()
    finally:
        await queue.close()
