"""A saved byline and its source select profile navigation and discovery, not new roles."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update

from pullbox.models import Creator, CreatorCredit, IssueCreator
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent
from pullbox.schemas.creator import billing
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services import character_discovery as discovery
from pullbox.services import creator_issues, creator_presentation
from pullbox.services.creator_registry import index_credits
from tests.ui.test_creator_matches import credits


def snapshot(role, *, source="comicvine_api", external="1", name="Kurt Busiek", copied=False):
    provider = "metron" if source == "metron_api" else "comicvine"
    origin = {"user_override": True, "copied_from": source} if copied else {"source": source}
    return MetadataSnapshot(
        entity_kind="issue",
        identities=(dict(namespace=provider, entity_kind="issue", external_id=external),),
        values=MetadataValues(credits=({"name": name, "role": role},) if role is not None else ()),
        origins=(
            FieldOrigin(field="credits", domain="core", observed_at=datetime.now(UTC), **origin),
        ),
    ).model_dump_json()


async def save(db, role, **options):
    creator = Creator(name="Kurt Busiek")
    db.add(creator)
    await db.flush()
    db.add(IssueCreator(issue_id=1, creator_id=creator.id, role=role))
    row = IssueMetadataBaseline(issue_id=1, revision=1, snapshot_json=snapshot(role, **options))
    db.add(row)
    await db.flush()
    return row


@pytest.mark.parametrize("role", ["other", ""])
async def test_verified_issue_byline_links_without_inventing_a_role(identity_probe_db, role):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, people = await credits(db, providers=("comicvine", "metron"), roles=(role, "writer"))
        await save(db, role)
        (card,) = [c for c in await creator_presentation.issue_cards(db, 1) if not c.additional]
        assert card.profile_id == people["comicvine"].id and card.role == role
        page, roles = await creator_issues.profile_page(
            db, (people["comicvine"],), limit=10, offset=0, role="", library=True
        )
        assert [item.id for item in page.items] == [1]
        assert roles == page.items[0].roles == ([role] if role else [])
        assert await db.scalar(select(IssueCreator.role)) == role
        assert not db.dirty and not db.new and not db.deleted


@pytest.mark.parametrize(
    "case", ["rival", "different role", "scope", "different issue", "alias", "changed", "custom"]
)
async def test_unspecified_role_never_proves_an_identity_alone(identity_probe_db, case):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await credits(db, count=1, providers=("comicvine",), roles=("other",))
        row = await save(db, "other")
        if case == "rival":
            await index_credits(
                db,
                1,
                "comicvine_api",
                "1",
                "42",
                billing("71", "Kurt Busiek", "other") + billing("72", "Kurt Busiek", "writer"),
            )
        elif case == "different role":
            await db.execute(update(CreatorCredit).values(role="", raw_role=""))
        elif case == "scope":
            await db.execute(update(CreatorCredit).values(scope="cover"))
        elif case == "alias":
            await db.execute(update(CreatorCredit).values(credited_as="Another name"))
        elif case == "different issue":
            row.snapshot_json = snapshot("other", external="999")
        elif case == "custom":
            row.snapshot_json = snapshot("other", source=None, copied=True)
        else:
            row.snapshot_json = snapshot("writer")
        await db.flush()
        (card,) = [c for c in await creator_presentation.issue_cards(db, 1) if not c.additional]
        assert card.profile_id is None and card.role == "other"


@pytest.mark.parametrize("copied", [False, True])
async def test_missing_coverage_tracks_the_accepted_source(identity_probe_db, monkeypatch, copied):
    async def sources(db):
        return {"comicvine_api": (1, 1), "metron_api": (1, 1)}

    monkeypatch.setattr(discovery, "_sources", sources)
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, _ = await credits(db, count=1, providers=("locg",), roles=("editor",))
        for ns in ("comicvine", "metron"):
            attrs = dict(
                identity_namespace=ns, verification_state="verified", evidence_kind="user_selection"
            )
            db.add(Parent(series_id=sid, external_id="42", **attrs))
            db.add(Link(issue_id=1, external_id="1", **attrs))
        row = await save(db, "writer", copied=copied)

        async def preview(provider):
            return await discovery.preview(
                db, sid, 1, page=None, source=provider, creators=True, missing_coverage=True
            )

        assert not (await preview("metron_api")).targets
        plan = await preview("comicvine_api")
        assert plan.online == plan.missing == 1
        (target,) = plan.targets
        assert await discovery._current(db, target, creators=True)
        row.snapshot_json = snapshot(None, copied=copied)
        await db.flush()
        assert not (await preview("comicvine_api")).targets
        row.snapshot_json = snapshot("artist", copied=copied)
        await db.execute(update(IssueCreator).values(role="artist"))
        assert (await preview("comicvine_api")).online == 1
        assert not await discovery._current(db, target, creators=True)
        await db.execute(update(IssueCreator).values(role="writer"))
        row.snapshot_json = snapshot("writer", source="metron_api", copied=copied)
        await db.flush()
        assert not (await preview("comicvine_api")).targets
        assert (await preview("metron_api")).online == 1
        assert await discovery.discover(db, target, creators=True) == (SourceStatus.NOT_QUERIED, 0)
        row.snapshot_json = snapshot("writer", copied=copied)
        await db.flush()
        await index_credits(
            db, 1, "locg", "1", "42", billing("71", "Kurt Busiek", "editor, writer")
        )
        await db.flush()
        assert not (await preview("comicvine_api")).targets


async def test_partial_file_billing_rechecks_only_unresolved_credits(
    identity_probe_db, monkeypatch
):
    async def sources(db):
        return {"comicvine_api": (1, 1), "locg": (1, 1)}

    monkeypatch.setattr(discovery, "_sources", sources)
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, _ = await credits(db, count=1, providers=("locg",))
        attrs = dict(
            identity_namespace="comicvine",
            verification_state="verified",
            evidence_kind="user_selection",
        )
        db.add(Parent(series_id=sid, external_id="42", **attrs))
        db.add(Link(issue_id=1, external_id="1", **attrs))
        writer, artist = Creator(name="Kurt Busiek"), Creator(name="Test Artist")
        db.add_all([writer, artist])
        await db.flush()
        db.add(IssueCreator(issue_id=1, creator_id=writer.id, role="writer"))

        async def preview():
            await db.flush()
            return await discovery.preview(
                db, sid, 1, page=None, source="comicvine_api", creators=True, missing_coverage=True
            )

        assert not (await preview()).targets
        saved = IssueCreator(issue_id=1, creator_id=artist.id, role="cover")
        db.add(saved)
        plan = await preview()
        assert plan.online == plan.missing == 1
        (target,) = plan.targets
        assert target["source"] == "comicvine_api" and await discovery._current(db, target, True)
        saved.role = "writer"
        assert (await preview()).online == 1
        assert not await discovery._current(db, target, True)
        saved.role = "cover"
        await index_credits(
            db,
            1,
            "locg",
            "1",
            "42",
            billing(71, "Kurt Busiek", "writer") + billing(72, "Test Artist", "cover"),
        )
        assert not (await preview()).targets
        assert await discovery.discover(db, target, creators=True) == (SourceStatus.NOT_QUERIED, 0)


async def test_missing_coverage_does_not_substitute_an_unrelated_source(
    identity_probe_db, monkeypatch
):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(discovery, "_sources", AsyncMock(return_value={"metron_api": (1, 1)}))
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, _ = await credits(db, count=1, providers=())
        attrs = dict(
            identity_namespace="metron",
            verification_state="verified",
            evidence_kind="user_selection",
        )
        db.add(Parent(series_id=sid, external_id="42", **attrs))
        db.add(Link(issue_id=1, external_id="1", **attrs))
        await save(db, "writer", source="comicvine_local")
        plan = await discovery.preview(
            db, sid, 1, page=None, source="metron_api", creators=True, missing_coverage=True
        )
        assert not plan.targets and not plan.online
