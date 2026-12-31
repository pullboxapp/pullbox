"""Refresh retains provider-specific choices independently of transport caching."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityNamespace as Namespace
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models.metadata_identity import SeriesProviderObservation
from pullbox.models.provider_cache import MetadataProviderCacheEntry
from pullbox.schemas.metadata_sources import ProviderSeriesRead, SourceCapability
from pullbox.services import editor_observations, metadata_read_cache, series_editor_sources
from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
from pullbox.services.metadata_series_refresh import (
    refresh_series_catalog_from_sources,
    refresh_series_from_sources,
)
from pullbox.services.metadata_sources import default_policy
from pullbox.services.publication_evidence import Catalogs
from pullbox.services.publication_reconciliation import preview
from tests.integration.metadata_identity.test_issue_refresh import IssueAdapter, reader
from tests.integration.metadata_identity.test_publication_reconciliation import seed as linked
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import (
    RefreshAdapter,
    refresh_registry,
    seed,
)


async def test_refresh_retains_series_and_issue_choices_until_link_changes(identity_probe_db):
    _, factory, _ = identity_probe_db
    sid, iid, data = await seed(factory)
    data.series.description = "First comparison"
    data.series.publication_type = "Omnibus"
    data.series.resource_url = "https://metron.cloud/series/example/"
    async with factory() as db:
        await refresh_series_from_sources(db, sid, registry=refresh_registry(RefreshAdapter(data)))
        await db.commit()
    async with factory() as db:
        await refresh_issue_from_sources(
            db, iid, gcd_api_enabled=False, registry=reader(IssueAdapter(data.issues[0]))
        )
        await db.commit()
    async with factory() as db:
        assert not await db.scalar(select(MetadataProviderCacheEntry))
        saved = (await db.scalars(select(SeriesProviderObservation))).one()
        links = await series_editor_sources._links(db, sid)
        values = series_editor_sources._retained_values(
            saved.values_json, sid, Source.METRON_API, links
        )
        assert values["description"] == "First comparison"
        assert "resource_url" not in values
        from pullbox.schemas.metadata_sources import ProviderIssueRead

        bindings = await editor_observations.issue_bindings(db, iid, sid)
        retained = await editor_observations.retained(db, bindings, ProviderIssueRead)
        assert retained[Source.METRON_API][1].title == "Original issue title"
        pk, external, revision = links[Namespace.METRON]
        links[Namespace.METRON] = (pk, external, revision + 1)
        assert (
            series_editor_sources._retained_values(saved.values_json, sid, Source.METRON_API, links)
            is None
        )
    data.series.description = "Rolled back"
    async with factory() as db:
        await refresh_series_from_sources(db, sid, registry=refresh_registry(RefreshAdapter(data)))
        await db.rollback()
    async with factory() as db:
        assert (await db.scalar(select(SeriesProviderObservation))).values_json == saved.values_json


@pytest.mark.parametrize(
    "state", ["disabled", "missing", "expired", "changed", "conflict", "cross", "fresh", "wrong_id"]
)
async def test_publication_comparison_diagnostics(identity_probe_db, state, monkeypatch):
    _, factory, _ = identity_probe_db
    source = Source.METRON_API
    policy = default_policy(source)
    policy.enabled = state != "disabled"
    policy.credential_configured = True
    policy.revision = 8
    policy._response_revision = 6

    async def catalogs(db, policies):
        return Catalogs([policy], [policy] if policy.enabled else [], None, False)

    monkeypatch.setattr(Catalogs, "open", catalogs)
    async with factory.begin() as db:
        series, link, _ = await linked(db)
        saved = await db.scalar(select(SeriesProviderObservation))
        if state == "changed":
            link.revision += 1
        elif state == "conflict":
            saved.external_id = "77"
        elif state == "cross":
            saved.values_json = {
                **saved.values_json,
                "cross_identities": [
                    {"namespace": "metron", "entity_kind": "series", "external_id": "77"}
                ],
            }
        else:
            await db.delete(saved)
        if state in {"expired", "fresh", "wrong_id"}:
            now = datetime.now(UTC)
            key, request = metadata_read_cache._address(
                source, 6, SourceCapability.SERIES_DETAILS, link.external_id, 1
            )
            db.add(
                MetadataProviderCacheEntry(
                    provider_name=source.value,
                    cache_kind=metadata_read_cache._KIND,
                    cache_key=key,
                    request=request,
                    payload={
                        "status": "ok",
                        "data": {
                            "source": source.value,
                            "identity_namespace": "metron",
                            "external_id": "77" if state == "wrong_id" else link.external_id,
                            "title": "A Collection",
                            "year_start": 2020,
                            "series_type": "omnibus",
                        },
                    },
                    fetched_at=now - timedelta(days=3 if state == "expired" else 0),
                    expires_at=now + timedelta(days=-1 if state == "expired" else 1),
                )
            )
        sid = series.id
    async with factory() as db:
        plan = await preview(db)
        (group,) = plan.groups
        assert group.series.id == sid
        messages = {n.provider: n.reason for n in group.notices}
        if state == "fresh":
            assert group.series.verified_fields and "Metron" not in messages
        else:
            assert not group.series.verified_fields
            assert messages["Metron"] == ("conflict" if state in {"cross", "wrong_id"} else state)
        assert not (db.dirty or db.deleted or db.new)


@pytest.mark.parametrize(
    "source,local",
    [(Source.COMICVINE_API, Source.COMICVINE_LOCAL), (Source.GCD_API_V2, Source.GCD_LOCAL)],
)
async def test_api_comparisons_outlive_the_cache_and_local_reads(identity_probe_db, source, local):
    from pullbox.models.metadata_identity import SeriesExternalIdentity

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, metron, _ = await linked(db)
        link = SeriesExternalIdentity(
            series_id=series.id,
            external_id="41",
            identity_namespace=source.identity_namespace,
            verification_state=metron.verification_state,
            evidence_kind=metron.evidence_kind,
        )
        db.add(link)
        await db.flush()
        profile = ProviderSeriesRead(
            source=source,
            identity_namespace=source.identity_namespace,
            external_id="41",
            title="A Collection",
            year_start=2020,
            series_type="omnibus",
        )
        now = datetime.now(UTC)
        await series_editor_sources.remember_profiles(
            db,
            series.id,
            [
                (profile, now),
                (profile.model_copy(update={"title": "Older"}), now - timedelta(days=1)),
                (profile.model_copy(update={"source": local}), now + timedelta(seconds=1)),
                (profile.model_copy(update={"external_id": "42"}), now + timedelta(seconds=2)),
            ],
        )
    async with factory() as db:
        saved = await db.scalar(
            select(SeriesProviderObservation).where(
                SeriesProviderObservation.identity_id == link.id
            )
        )
        assert saved.checked_at == now
        assert saved.values_json["source"] == source.value
        assert saved.values_json["values"]["title"] == "A Collection"
        assert saved.values_json["publication"]["edition_types"] == ["omnibus"]
        assert not await db.scalar(select(MetadataProviderCacheEntry))


async def test_cache_first_does_not_redate_a_saved_comparison(identity_probe_db):
    _, factory, _ = identity_probe_db
    sid, _, data = await seed(factory)
    adapter = RefreshAdapter(data)
    from tests.integration.metadata_identity.test_shared_metadata_cache import (
        registry as cached_registry,
    )

    registry = cached_registry(factory, adapter, datetime.now(UTC))
    async with factory() as db:
        await refresh_series_from_sources(db, sid, registry=registry)
        await db.commit()
    async with factory.begin() as db:
        await series_editor_sources.remember_profiles(
            db,
            sid,
            [(data.series.model_copy(update={"description": "More recent"}), datetime.now(UTC))],
        )
    adapter.calls.clear()
    async with factory() as db:
        await refresh_series_catalog_from_sources(db, sid, registry=registry, cache_first=True)
        await db.commit()
    async with factory() as db:
        assert not any(call[0] == "series" for call in adapter.calls)
        saved = await db.scalar(select(SeriesProviderObservation))
        assert saved.values_json["values"]["description"] == "More recent"


async def test_baseline_mismatch_names_only_the_changed_provider(identity_probe_db):
    from pullbox.core.metadata_identity import ExternalIdentityRef, MetadataEntityKind
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
    from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, metron, locg = await linked(db)
        kind = MetadataEntityKind.SERIES
        snapshot = MetadataSnapshot(
            entity_kind=kind,
            identities=(
                ExternalIdentityRef(Namespace.LOCG, kind, locg.external_id),
                ExternalIdentityRef(Namespace.METRON, kind, metron.external_id),
            ),
            values=MetadataValues(title=series.title),
        )
        await save_metadata_baselines(db, [MetadataBaselineWrite(series.id, snapshot)])
        metron.external_id = "77"
    async with factory() as db:
        (group,) = (await preview(db)).groups
        assert group.series.status == "Needs review" and not group.series.verified_fields
        assert "Metron" in group.series.reason and "LOCG" not in group.series.reason
        assert "Metadata Sources" in group.series.reason


async def test_wrong_locg_parent_is_a_conflict_even_when_disabled(identity_probe_db):
    from pullbox.providers.metadata.locg import SeriesHit
    from pullbox.services.locg_series_editor import SeriesFacts

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series, _, locg = await linked(db)
        facts = SeriesFacts(
            series_id=series.id, revision=locg.revision, hit=SeriesHit(id=77, title=series.title)
        )
        db.add(
            SeriesProviderObservation(
                identity_id=locg.id,
                external_id=locg.external_id,
                checked_at=datetime.now(UTC),
                values_json=facts.model_dump(mode="json"),
            )
        )
    async with factory() as db:
        (group,) = (await preview(db)).groups
        assert {n.provider: n.reason for n in group.notices} == {"LOCG": "conflict"}
