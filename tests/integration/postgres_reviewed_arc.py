"""Create a reviewed arc in SQLite and open its saved catalog on the migrated database."""

from contextlib import asynccontextmanager

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import IssueStoryArc, LibraryRoot, StoryArc, StoryArcExternalIdentity
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.gcd_local_database import validate_candidate
from pullbox.schemas.metadata_arc_catalog import ArcCatalogAdd, ArcCatalogSelection
from pullbox.schemas.metadata_sources import SourcePolicyWrite, SourceSettings
from pullbox.services.gcd_local_activation import activate_snapshot
from pullbox.services.metadata_arc_commands import (
    describe_arc_catalog,
    fetch_current_arc_catalog,
    saved_arc_source,
    source_arc_add_transaction,
)
from pullbox.services.metadata_sources import read_source_policies, save_source_policy


@asynccontextmanager
async def _session(url):
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()


async def _membership(session, arc_id):
    rows = await session.execute(
        select(
            IssueStoryArc.id,
            IssueStoryArc.issue_id,
            IssueStoryArc.sequence_number,
            IssueStoryArc.source_issue_id,
            IssueStoryArc.resolution_state,
            IssueStoryArc.sync_eligible,
        )
        .where(IssueStoryArc.story_arc_id == arc_id)
        .order_by(IssueStoryArc.sequence_number)
    )
    return [tuple(row) for row in rows]


async def validate_dump(url, dump):
    source = MetadataSource.GCD_LOCAL
    candidate = await validate_candidate(str(dump))
    await GcdLocalSource(candidate).check()
    async with _session(url) as session:
        async with session.begin():
            base = next(p for p in await read_source_policies(session) if p.source is source)
            policy = await save_source_policy(
                session,
                source,
                SourcePolicyWrite(
                    revision=base.revision,
                    enabled=True,
                    priority=base.priority,
                    settings=SourceSettings(database_path=str(dump)),
                ),
            )
            await activate_snapshot(session, candidate)
        return policy.revision


async def add_in_sqlite(database, dump, library):
    url = f"sqlite+aiosqlite:///{database}"
    revision = await validate_dump(url, dump)
    async with _session(url) as session:
        async with session.begin():
            root = LibraryRoot(name="Reviewed arc", path=str(library), allow_managed_writes=True)
            session.add(root)
            await session.flush()
            root_id = root.id
        selected = ArcCatalogSelection(
            source=MetadataSource.GCD_LOCAL, external_id="4", source_revision=revision
        )
        preview = await fetch_current_arc_catalog(session, selected, gcd_api_enabled=False)
        review = await describe_arc_catalog(session, preview)
        assert [i.external_id for i in review.issues] == ["15", "10", "11"]
        decision = ArcCatalogAdd(
            **selected.model_dump(),
            fingerprint=review.fingerprint,
            file_defaults_fingerprint=review.file_defaults_fingerprint,
            ordered_issue_ids=["11", "15", "10"],
            skipped_issue_ids=["15"],
            library_root_id=root_id,
        )
        await session.rollback()
        async with source_arc_add_transaction(session, preview, decision) as result:
            arc_id = result.arc.id
        members = await _membership(session, arc_id)
        assert [(r[3], r[4].value) for r in members] == [
            ("11", "resolved"),
            ("15", "skipped"),
            ("10", "resolved"),
        ]
        return arc_id, members


async def check_after_cutover(url, arc_id, expected):
    async with _session(url) as session:
        assert session.get_bind().dialect.name == "postgresql"
        arc = await session.get(StoryArc, arc_id)
        selection = saved_arc_source(arc)
        assert selection and selection.source is MetadataSource.GCD_LOCAL
        assert selection.external_id == "4"
        identity = (
            await session.scalars(
                select(StoryArcExternalIdentity).where(
                    StoryArcExternalIdentity.story_arc_id == arc_id
                )
            )
        ).one()
        assert (identity.source, identity.external_id, identity.verification_state.value) == (
            "gcd",
            "4",
            "verified",
        )
        policy = next(
            p for p in await read_source_policies(session) if p.source is selection.source
        )
        assert policy.enabled
        query = ArcCatalogSelection(**selection.model_dump(), source_revision=policy.revision)
        preview = await fetch_current_arc_catalog(session, query, gcd_api_enabled=False)
        review = await describe_arc_catalog(session, preview, story_arc_id=arc_id)
        assert (
            review.changes
            and not review.changes.added_issue_ids
            and not review.changes.removed_issue_ids
        )
        assert await _membership(session, arc_id) == expected
