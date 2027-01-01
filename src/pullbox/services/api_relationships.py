"""Offline projections of the same library decisions used in the issue editors."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.models import LibraryFile, LibrarySubject
from pullbox.schemas.api_relationships import (
    Byline,
    CatalogCover,
    CharacterDetail,
    CharacterIdentity,
    CreatorBilling,
    CreatorDetail,
    DigitalCopy,
    ProfileIdentity,
    SavedCharacter,
    SubjectDetail,
)
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.services import (
    character_links,
    character_presentation,
    creator_profiles,
    file_variants,
    subject_relationships,
)
from pullbox.services.issue_creator_links import target
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.relationship_projection import character_memberships, creator_memberships
from pullbox.utilities.export_covers import cover_rows


def _billing(pid: int | None, credits: list[MetadataCredit], review: bool) -> CreatorBilling:
    return CreatorBilling(
        profile_id=pid,
        credits=[
            Byline(credited_as=credit.name, role=role, scope=target(role))
            for credit in credits
            for role in credit.role.split(", ")
        ],
        review=review,
    )


async def bylines(db: AsyncSession, iid: int) -> list[CreatorBilling]:
    records, _ = await creator_memberships(db, [iid])
    saved = records[iid]
    rows = [_billing(pid, credits, pid in saved.review) for pid, credits in saved.linked.items()]
    rows.extend(_billing(None, [credit], flagged) for credit, flagged in saved.local)
    return sorted(
        rows, key=lambda row: (row.credits[0].credited_as.casefold(), row.profile_id or 0)
    )


async def cast(db: AsyncSession, iid: int) -> list[SavedCharacter]:
    records, _ = await character_memberships(db, [iid])
    people = records[iid]
    return [
        SavedCharacter(
            name=name,
            profile_id=pid,
            roles=sorted(people.roles.get(pid, set())) if pid is not None else [],
            stale=people.members[name].state == "stale",
        )
        for name, pid in people.saved
    ]


async def creator(db: AsyncSession, pid: int) -> CreatorDetail:
    people = await creator_profiles.group(db, pid)
    if not people:
        raise NotFoundError("Creator", pid)
    display = creator_profiles.presentation(people, await read_source_policies(db))
    return CreatorDetail.model_validate(
        {
            **display,
            "id": people[0].id,
            "identities": [
                ProfileIdentity(
                    id=p.id,
                    provider=IdentityNamespace(p.namespace),
                    external_id=p.external_id,
                    name=p.name,
                )
                for p in people
            ],
        }
    )


async def character(db: AsyncSession, pid: int) -> CharacterDetail:
    group = (await character_links.profile_groups(db, {pid})).get(pid)
    if not group:
        raise NotFoundError("Character", pid)
    prefs = character_presentation.Preferences(await read_source_policies(db))
    display = await prefs.modal_profile(db, group)
    return CharacterDetail(
        id=group[0].id,
        name=display["name"],
        alternate_name=display["alternate_name"],
        description=display["description"],
        aliases=display["aliases"],
        universes=display["universes"],
        field_sources={k: v for k, v in display["field_sources"].items() if k != "portrait_url"},
        identities=[
            CharacterIdentity(
                id=p.id,
                provider=IdentityNamespace.LOCG
                if p.source == "locg"
                else MetadataSource(p.source).identity_namespace,
                source=p.source,
                external_id=p.external_id,
                name=p.name,
                universe_id=p.universe_id or None,
            )
            for p in group
        ],
    )


async def subject(db: AsyncSession, pid: int) -> SubjectDetail:
    # A retained identity without any verified saved membership is not navigable.
    page = await subject_relationships.list_issues(db, pid, limit=1, offset=0)
    person = await db.get(LibrarySubject, pid) if page else None
    if person is None:
        raise NotFoundError("Subject", pid)
    result = SubjectDetail.model_validate(person)
    result.universe_id = result.universe_id or None
    return result


async def variants(db: AsyncSession, iid: int) -> list[CatalogCover]:
    rows, _ = await cover_rows(db, {iid}, [], include_variants=True, include_registry=True)
    return [CatalogCover.model_validate(row) for row in rows.get(iid, [])]


async def ownership(db: AsyncSession, iid: int) -> list[DigitalCopy]:
    files = list(
        await db.scalars(
            select(LibraryFile)
            .where((LibraryFile.issue_id == iid) | (LibraryFile.copy_issue_id == iid))
            .order_by(LibraryFile.issue_id.is_(None), LibraryFile.id)
        )
    )
    choices = await file_variants.reviews(db, iid) if files else {}
    result = []
    for file in files:
        choice = choices.get(file.id)
        result.append(
            DigitalCopy(
                id=file.id,
                primary=file.issue_id == iid,
                file_format=file.file_format,
                storage_mode=file.storage_mode,
                page_count=file.page_count,
                cover_status=choice.status if choice else "unidentified",
                variant_id=choice.variant_id if choice else None,
                variant_name=choice.name if choice else None,
                printing=choice.printing if choice else None,
                is_reprint=choice.is_reprint if choice else None,
            )
        )
    return result
