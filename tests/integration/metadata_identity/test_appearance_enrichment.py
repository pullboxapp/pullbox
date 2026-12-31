"""The reviewed list, source and identifiers are one consent boundary per field."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.models import Issue
from pullbox.models.issue import IssueAppearance, IssueUniverse
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.metron_normalization import issue_detail
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import (
    MetadataDomain,
    MetadataFetch,
    ProviderIssueRead,
    SourceStatus,
)
from pullbox.services.character_registry import cast
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    load_metadata_baseline,
    save_metadata_baselines,
)
from pullbox.services.metadata_enrichment import (
    EnrichmentCatalog,
    EnrichmentFields,
    preview_series_enrichment,
    save_reviewed_enrichment,
)
from pullbox.services.metadata_issue_appearances import read_appearances
from pullbox.services.metadata_issue_universes import read_universes
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
from tests.ui.test_enrichment_jobs import seed_cached_details


async def setup(factory, monkeypatch, priority=2, *, path="/catalog/gcd.db"):
    sid, iid = await seed_cached_details(factory, MetadataSource.METRON_API, priority=priority)
    async with factory.begin() as db:
        db.add(
            MetadataSourceConfig(
                source="gcd_local", enabled=True, priority=5, settings={"database_path": path}
            )
        )
        attrs = dict(
            identity_namespace="gcd", verification_state="verified", evidence_kind="user_selection"
        )
        db.add(SeriesExternalIdentity(series_id=sid, external_id="800", **attrs))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="801", **attrs))
    monkeypatch.setattr(
        "pullbox.services.gcd_local_activation.active_snapshot",
        AsyncMock(return_value=SimpleNamespace(path=path)),
    )
    gcd = ProviderIssueRead(
        source=MetadataSource.GCD_LOCAL,
        identity_namespace=IdentityNamespace.GCD,
        external_id="801",
        series_external_id="800",
        issue_number_text="1",
        list_choices={"characters": ("Diana",), "teams": ("Justice League",)},
        resource_ids={"characters": ("123",), "teams": ("99",)},
    )
    monkeypatch.setattr(
        GcdLocalSource,
        "issue",
        AsyncMock(return_value=MetadataFetch(status=SourceStatus.OK, data=gcd)),
    )
    metron = issue_detail(
        dict(
            id=101,
            series={"id": 42},
            number="1",
            title="Not requested",
            characters=[{"id": 44, "name": "Wonder Woman"}, {"id": 55, "name": "Steve Trevor"}],
            locations=[{"id": 33, "name": "Themyscira"}],
            universes=[
                {"id": 41, "name": "Earth", "designation": "001"},
                {"id": 42, "name": "Earth", "designation": "2"},
            ],
        )
    )
    monkeypatch.setattr(
        "pullbox.services.metadata_read_cache.MetadataReadCache.peek_issue",
        AsyncMock(return_value=(datetime.now(UTC), metron)),
    )
    return sid, iid, metron


async def test_gcd_discovery_requests_structured_stories_only_after_confirmation(
    identity_probe_db, monkeypatch, tmp_path
):
    import hashlib
    import sqlite3
    from contextlib import closing

    from pullbox.providers.metadata.gcd_local_contents import read_contents
    from pullbox.services import character_discovery
    from tests.integration.metadata_identity.test_character_providers import linked_catalog

    _, factory, _ = identity_probe_db
    path = tmp_path / "catalog.db"
    sid, iid, _ = await setup(factory, monkeypatch, path=str(path))
    with closing(sqlite3.connect(linked_catalog(path))) as connection:
        connection.row_factory = sqlite3.Row
        entries = read_contents(connection, 9000)
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    snapshot = SimpleNamespace(path=str(path), sha256=checksum)
    monkeypatch.setattr(
        character_discovery, "mounted_catalog_checksum", AsyncMock(return_value=checksum)
    )
    monkeypatch.setattr(character_discovery, "active_snapshot", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(
        "pullbox.services.gcd_local_activation.active_snapshot", AsyncMock(return_value=snapshot)
    )
    GcdLocalSource.issue.return_value.data.indexed_contents = entries
    async with factory() as db:
        plan = await character_discovery.preview(db, sid, 1, source="gcd_local")
        assert plan.missing == 1 and plan.online == 0
        GcdLocalSource.issue.assert_not_awaited()
        status, count = await character_discovery.discover(db, plan.targets[0])
        assert status == SourceStatus.OK and count > 0
        assert GcdLocalSource.issue.await_args.kwargs["include_contents"]
        assert {person.source for person in await cast(db, iid)} == {"gcd_local"}
        assert not await db.scalar(select(IssueAppearance))
        assert not (await character_discovery.preview(db, sid, 1, source="gcd_local")).missing


async def preview(db, sid):
    return await preview_series_enrichment(
        db,
        sid,
        catalog=EnrichmentCatalog.LOCAL_CACHED,
        fields=EnrichmentFields.parse("appearances"),
    )


@pytest.mark.parametrize("priority", [2, 8])
async def test_priority_is_per_list_and_apply_is_idempotent(
    identity_probe_db, monkeypatch, priority
):
    _, factory, _ = identity_probe_db
    sid, iid, _ = await setup(factory, monkeypatch, priority)
    async with factory() as db:
        page = await preview(db, sid)
        (record,) = page.records
        assert {p.key: (p.value, p.source) for p in record.proposals} == {
            "characters": ("Wonder Woman; Steve Trevor", "Metron (cached)")
            if priority == 2
            else ("Diana", "GCD Local"),
            "teams": ("Justice League", "GCD Local"),
            "locations": ("Themyscira", "Metron (cached)"),
            "universes": ("Earth (designation: 001); Earth (designation: 2)", "Metron (cached)"),
        }
        assert not await read_appearances(db, [iid])
        assert not await cast(db, iid)
        await save_reviewed_enrichment(db, page)
        await db.commit()
    async with factory() as db:
        issue = await db.get(Issue, iid)
        assert issue.title == "Already set" and issue.page_count is None
        # A higher priority list in the editor must not hide verified Metron credits.
        assert {c.external_id for c in await cast(db, iid)} == {"44", "55"}
        rows = await read_appearances(db, [iid])
        assert rows[iid, "characters"] == (
            [(0, "Wonder Woman", "metron_api", "44"), (1, "Steve Trevor", "metron_api", "55")]
            if priority == 2
            else [(0, "Diana", "gcd_local", "123")]
        )
        assert rows[iid, "teams"] == [(0, "Justice League", "gcd_local", "99")]
        assert rows[iid, "locations"] == [(0, "Themyscira", "metron_api", "33")]
        assert [row.designation for row in (await read_universes(db, [iid]))[iid]] == ["001", "2"]
        saved = await load_metadata_baseline(db, MetadataEntityKind.ISSUE, iid)
        assert all(o.provider_managed and o.copied_from for o in saved.snapshot.origins)
        origin = next(o for o in saved.snapshot.origins if o.field == "universes")
        assert origin.resource_ids == ("41", "42")
        assert not (await preview(db, sid)).proposal_count


async def test_a_list_is_not_a_gap_and_ids_are_bound_to_consent(identity_probe_db, monkeypatch):
    _, factory, _ = identity_probe_db
    sid, iid, metron = await setup(factory, monkeypatch)
    async with factory.begin() as db:
        state = await read_series_refresh_state(db, sid)
        issue = state.issues[0]
        snapshot = MetadataSnapshot(
            entity_kind=MetadataEntityKind.ISSUE,
            identities=issue.identities,
            values=MetadataValues(issue_number_text="1", teams=("Keep",)),
            origins=tuple(
                FieldOrigin(
                    field=key,
                    domain=MetadataDomain.CORE,
                    observed_at=datetime.now(UTC),
                    user_override=key == "locations",
                    provider_managed=key != "locations",
                )
                for key in ("teams", "locations", "universes")
            ),
        )
        await save_metadata_baselines(db, [MetadataBaselineWrite(iid, snapshot, 0)])
    async with factory() as db:
        page = await preview(db, sid)
        assert [p.key for p in page.records[0].proposals] == ["characters"]
        metron.resource_ids["characters"] = ("77", "55")
        assert (await preview(db, sid)).fingerprint() != page.fingerprint()
        metron.series_external_id = "555"
        conflict = await preview(db, sid)
        assert conflict.records[0].identity_conflict and not conflict.proposal_count
        assert (await read_appearances(db, [iid]))[iid, "teams"] == [(0, "Keep", None, None)]


@pytest.mark.parametrize("field", ["characters", "universes"])
async def test_untracked_rows_after_preview_are_not_gaps(identity_probe_db, monkeypatch, field):
    _, factory, _ = identity_probe_db
    sid, iid, _ = await setup(factory, monkeypatch)
    async with factory() as db:
        reviewed = await preview(db, sid)
        assert field in {p.key for p in reviewed.records[0].proposals}
    model = IssueUniverse if field == "universes" else IssueAppearance
    async with factory.begin() as db:
        db.add(
            model(
                issue_id=iid,
                position=0,
                name="Keep",
                **({} if field == "universes" else {"kind": field}),
            )
        )
    async with factory() as db:
        with pytest.raises(ValueError, match=f"{field.capitalize()} changed"):
            await save_reviewed_enrichment(db, reviewed)
        await db.rollback()
        with pytest.raises(ValueError, match=f"{field.capitalize()} changed"):
            await preview(db, sid)
        assert await db.scalar(select(model.name).where(model.issue_id == iid)) == "Keep"
