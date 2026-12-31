"""Cover image serving API — resolves covers from series folders or legacy storage.

Series folder covers take priority over the legacy ``data/covers/`` directory.
Returns proper image responses with caching headers, or 404 if no cover exists.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from pullbox.api.deps import AuthenticatedUser, DbSession  # noqa: TC001
from pullbox.config import get_settings
from pullbox.core.exceptions import NotFoundError
from pullbox.core.library_root_resolution import resolve_path_inside_roots
from pullbox.models.issue import Issue
from pullbox.models.series import Series
from pullbox.models.story_arc import StoryArc
from pullbox.schemas.issue import CharacterIssueRead, CreatorIssueRead, SubjectIssueRead
from pullbox.schemas.issue_subjects import SavedSubject
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services import (
    character_artwork,
    character_issues,
    character_links,
    character_presentation,
    character_profiles,
    character_registry,
    creator_artwork,
    creator_issues,
    creator_profiles,
    subject_relationships,
    variant_artwork,
)
from pullbox.services.cover_cache_service import (
    cache_series_cover,
    cache_story_arc_cover,
    resolve_series_cover_file,
    resolve_story_arc_cover_file,
)
from pullbox.services.cover_files import grid_file, thumbnail_only
from pullbox.services.cover_url_service import story_arc_provider_cover_url
from pullbox.services.gcd_variant_artwork import Variant, artwork, list_variants
from pullbox.services.library_artwork import active_queue
from pullbox.services.locg_budget import ArtworkDeferredError
from pullbox.services.metadata_sources import read_source_policies

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["covers"], include_in_schema=False)

# Series cover URLs are authenticated and versioned by callers, so private
# browser caching keeps grid/list navigation snappy without shared caching.
_VERSIONED_CACHE_HEADERS = {"Cache-Control": "private, max-age=31536000, immutable"}
_REVALIDATING_CACHE_HEADERS = {"Cache-Control": "private, no-cache, max-age=0, must-revalidate"}


def _serve_image(
    path: Path,
    *,
    cache_headers: dict[str, str] | None = None,
) -> FileResponse:
    """Return a FileResponse for an image with caching headers."""
    response_headers = cache_headers or _VERSIONED_CACHE_HEADERS
    path = path.expanduser().resolve(strict=True)
    # Infer media type from extension
    suffix = path.suffix.lower()
    media_type = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }.get(suffix, "image/jpeg")

    return FileResponse(
        path=path,
        media_type=media_type,
        headers=response_headers,
    )


def _serve_issue_image(path: Path) -> FileResponse:
    """Return an issue image without immutable caching for unversioned callers."""
    return _serve_image(path, cache_headers=_REVALIDATING_CACHE_HEADERS)


def _find_cover_file(directory: Path, stem: str) -> Path | None:
    """Look for a cover file with any common image extension."""
    root = directory.expanduser().resolve(strict=False)
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        try:
            candidate = resolve_path_inside_roots(root / f"{stem}{ext}", [root], require_file=True)
        except ValueError:
            continue
        if candidate.is_file():
            return candidate
    return None


# ── Series Cover ──────────────────────────────────────────────────


@router.get("/series/{series_id}/cover")
async def get_series_cover(
    series_id: int,
    _user: AuthenticatedUser,
    session: DbSession,
    thumbnail: bool = False,
    full: bool = False,
) -> Response:
    """Serve the series cover image.

    Resolution order:
    1. ``{series.path}/cover.{ext}`` (series folder)
    2. ``{covers_dir}/{series_id}/series.{ext}`` (legacy location)
    3. 404
    """
    series = await session.get(Series, series_id)
    if series is None:
        raise NotFoundError("Series", series_id)

    from pullbox.services.cover_resolver import resolve_covers_dir

    async def respond(path: Path) -> Response:
        if thumbnail:
            directory = await resolve_covers_dir(session) / str(series_id)
            path = await asyncio.to_thread(grid_file, path, directory, "series")
        return _serve_image(path)

    # 1-3. Try any existing local cover location
    cover = await resolve_series_cover_file(session, series)
    if cover:
        if (
            full
            and not thumbnail
            and series.cover_path == f"/api/v1/series/{series_id}/cover"
            and cover == await resolve_covers_dir(session) / str(series_id) / "series.jpg"
            and (queue := active_queue(session.bind))
            and await asyncio.to_thread(thumbnail_only, cover)
        ):
            await session.rollback()
            if not await queue.ensure(series_id, 0) or await asyncio.to_thread(
                thumbnail_only, cover
            ):
                return Response(status_code=404, headers={"Cache-Control": "no-store"})
            return _serve_image(cover, cache_headers=_REVALIDATING_CACHE_HEADERS)
        if not series.cover_path:
            series.cover_path = f"/api/v1/series/{series.id}/cover"
            await session.commit()
        return await respond(cover)

    # 4. Download and cache a remote cover on demand
    if series.cover_url or (full and not thumbnail):
        if queue := active_queue(session.bind):
            await session.rollback()
            if await queue.ensure(series_id, 0):
                series = await session.get(Series, series_id)
                if series and (existing := await resolve_series_cover_file(session, series)):
                    return await respond(existing)
            return Response(status_code=404, headers={"Cache-Control": "no-store"})
        cover = await cache_series_cover(session, series)
        if cover:
            await session.commit()
            return await respond(cover)

    # 5. No cover found
    return Response(status_code=404)


# ── Story Arc Cover ───────────────────────────────────────────────


@router.get("/story-arcs/{story_arc_id}/cover")
async def get_story_arc_cover(
    story_arc_id: int,
    _user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Serve cached provider artwork for one Story Arc."""
    story_arc = await session.get(StoryArc, story_arc_id)
    if story_arc is None:
        raise NotFoundError("Story Arc", story_arc_id)
    cover = await resolve_story_arc_cover_file(session, story_arc)
    if cover:
        if not story_arc.cover_path:
            story_arc.cover_path = f"/api/v1/story-arcs/{story_arc.id}/cover"
            await session.commit()
        return _serve_image(cover)
    provider_url = story_arc_provider_cover_url(story_arc)
    if provider_url:
        if not story_arc.cover_url:
            story_arc.cover_url = provider_url
        cover = await cache_story_arc_cover(session, story_arc)
        if cover:
            await session.commit()
            return _serve_image(cover)
    return Response(status_code=404)


# ── Issue Cover ───────────────────────────────────────────────────


@router.get("/issues/{issue_id}/subjects", response_model=list[SavedSubject])
async def get_issue_subjects(
    issue_id: Annotated[int, PathParam(gt=0, le=2**63 - 1)],
    _user: AuthenticatedUser,
    session: DbSession,
) -> list[SavedSubject]:
    """Read saved teams, locations and universes, without provider-only entries."""
    if await session.scalar(select(Issue.id).where(Issue.id == issue_id)) is None:
        raise HTTPException(404, "Issue not found.")
    return (await subject_relationships.read(session, [issue_id]))[issue_id]


@router.get("/subjects/{subject_id}/issues", response_model=PaginatedResponse[SubjectIssueRead])
async def get_subject_issues(
    subject_id: Annotated[int, PathParam(gt=0, le=2**63 - 1)],
    _user: AuthenticatedUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
) -> PaginatedResponse[SubjectIssueRead]:
    """List distinct library issues with a verified link to this subject."""
    result = await subject_relationships.list_issues(
        session, subject_id, limit=limit, offset=offset
    )
    if result is None:
        raise HTTPException(404, "No saved issues for this subject.")
    return result


@router.get("/issues/{issue_id}/characters")
async def get_characters(
    issue_id: int,
    _user: AuthenticatedUser,
    session: DbSession,
    include_supplemental: bool = False,
    grouped: bool = True,
) -> list[character_presentation.CastEntry] | list[character_registry.CastMember]:
    """Read one entry per confirmed character or the raw credits. No remote calls."""
    if grouped:
        return await character_presentation.issue_cast(
            session, issue_id, include_supplemental=include_supplemental
        )
    return await character_registry.cast(
        session, issue_id, include_supplemental=include_supplemental
    )


@router.get(
    "/characters/{character_id}/issues", response_model=PaginatedResponse[CharacterIssueRead]
)
async def get_character_issues(
    character_id: Annotated[int, PathParam(gt=0, le=2**31 - 1)],
    _user: AuthenticatedUser,
    session: DbSession,
    role: Annotated[str | None, Query(max_length=255, pattern=r"^\s*[^\s\x00][^\x00]*$")] = None,
    include_supplemental: bool = False,
    include_linked: bool | None = None,
    library: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
) -> PaginatedResponse[CharacterIssueRead]:
    """List provider appearances, or saved issue names across linked profiles with library=true."""
    if library and (include_supplemental or include_linked is False):
        raise HTTPException(
            422, "Saved characters use linked profiles without supplemental appearances."
        )
    result = await character_issues.list_issues(
        session,
        character_id,
        role=role,
        include_supplemental=include_supplemental,
        include_linked=bool(include_linked),
        library=library,
        limit=limit,
        offset=offset,
    )
    if result is None:
        raise HTTPException(404, "Character details unavailable.")
    return result


@router.get("/creators/{profile_id}/issues", response_model=PaginatedResponse[CreatorIssueRead])
async def get_creator_issues(
    profile_id: Annotated[int, PathParam(gt=0, le=2**63 - 1)],
    _user: AuthenticatedUser,
    session: DbSession,
    role: Annotated[str | None, Query(max_length=100, pattern=r"^\s*[^\s\x00][^\x00]*$")] = None,
    include_supplemental: bool = False,
    include_linked: bool = True,
    library: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
) -> PaginatedResponse[CreatorIssueRead]:
    """List provider credits, or accepted bylines for the linked profile with library=true."""
    if library and (include_supplemental or not include_linked):
        raise HTTPException(422, "Saved billing uses linked profiles without supplemental credits.")
    result = await creator_issues.list_issues(
        session,
        profile_id,
        limit=limit,
        offset=offset,
        role=role,
        include_linked=include_linked,
        include_supplemental=include_supplemental,
        library=library,
    )
    if result is None:
        raise HTTPException(404, "Creator details unavailable.")
    return result


@router.get("/creators/{profile_id}")
async def get_creator(
    profile_id: int, _user: AuthenticatedUser, session: DbSession
) -> dict[str, object]:
    if not 0 < profile_id <= 2**63 - 1 or not await creator_profiles.details(session, profile_id):
        raise HTTPException(404, "Creator details unavailable.")
    people = await creator_profiles.group(session, profile_id)
    person = next((p for p in people if p.id == profile_id), None)
    if not person:
        raise HTTPException(404, "Creator details unavailable.")
    portrait = creator_artwork.source(people)
    explicit = await creator_profiles.explicit_group(session, profile_id)
    return dict(
        id=person.id,
        name=person.name,
        namespace=person.namespace,
        external_id=person.external_id,
        aliases=person.aliases or [],
        biography=person.biography,
        resource_url=person.resource_url,
        has_portrait=portrait is not None,
        portrait_url=f"/api/v1/creators/{person.id}/portrait" if portrait else None,
        checked_at=person.checked_at,
        identity_links=[
            dict(
                field="cv_id" if target.namespace == "comicvine" else "gcd_id",
                metron_id=explicit[0].id,
                target_id=target.id,
                namespace=target.namespace,
                external_id=target.external_id,
            )
            for target in explicit[1:]
        ],
        presentation=creator_profiles.presentation(people, await read_source_policies(session)),
    )


@router.get("/creators/{profile_id}/portrait")
async def get_creator_portrait(
    profile_id: int,
    _user: AuthenticatedUser,
    session: DbSession,
    thumbnail: bool = False,
    cached_only: bool = False,
) -> Response:
    if not 0 < profile_id <= 2**63 - 1:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    queue = active_queue(session.bind)
    try:
        data = await creator_artwork.portrait(
            session,
            profile_id,
            queue.creator_portrait_fetch if queue else None,
            thumbnail=thumbnail,
            cached_only=cached_only,
        )
    except ArtworkDeferredError:
        return Response(status_code=503, headers={"Cache-Control": "no-store"})
    if not data:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    return Response(data, media_type="image/jpeg", headers=_REVALIDATING_CACHE_HEADERS)


@router.get("/characters/{character_id}")
async def get_character(
    character_id: int, _user: AuthenticatedUser, session: DbSession
) -> dict[str, object]:
    person = await character_profiles.details(session, character_id)
    if not person:
        raise HTTPException(404, "Character details unavailable.")
    groups, automatic = await character_links.resolve_profiles(session, {character_id})
    group = groups.get(character_id)
    if not group:
        raise HTTPException(404, "Character details unavailable.")
    preferences = character_presentation.Preferences(await read_source_policies(session))
    return dict(
        id=person.id,
        name=person.name,
        source=person.source,
        external_id=person.external_id,
        alternate_name=person.alternate_name,
        aliases=person.aliases or [],
        description=person.description,
        universe_id=person.universe_id or None,
        relationships=await character_registry.relationships(session, person),
        identity_links=await character_links.links_for(session, group),
        reviewed_locg_match=(
            [character_links.CharacterRef.of(p) for p in group]
            if len(group) > 1 and group[-1].source == "locg" and character_id not in automatic
            else None
        ),
        automatic_locg_match=(
            [character_links.CharacterRef.of(p) for p in group]
            if character_id in automatic
            else None
        ),
        presentation=preferences.display(group),
        resource_url=person.resource_url,
        portrait_url=f"/api/v1/characters/{person.id}/portrait" if person.image_url else None,
    )


@router.get("/characters/{character_id}/portrait")
async def get_portrait(
    character_id: int, _user: AuthenticatedUser, session: DbSession, thumbnail: bool = False
) -> Response:
    queue = active_queue(session.bind)
    try:
        data = await character_artwork.portrait(
            session, character_id, queue.portrait_fetch if queue else None, thumbnail=thumbnail
        )
    except ArtworkDeferredError:
        return Response(status_code=503, headers={"Cache-Control": "no-store"})
    if not data:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    return Response(data, media_type="image/jpeg", headers=_REVALIDATING_CACHE_HEADERS)


@router.get("/issues/{issue_id}/variants")
async def get_variants(
    issue_id: int, _user: AuthenticatedUser, session: DbSession
) -> list[variant_artwork.VariantView]:
    """Return consolidated, local observations without warming any images."""
    return await variant_artwork.variants(session, issue_id)


@router.get("/issues/{issue_id}/variants/gcd")
async def get_gcd_variants(
    issue_id: int, _user: AuthenticatedUser, session: DbSession
) -> list[Variant]:
    """Local listings only; opening the list does not fetch any images."""
    return await list_variants(session, issue_id)


@router.get("/issues/{issue_id}/variants/gcd/{variant_id}/cover")
async def get_gcd_variant_cover(
    issue_id: int, variant_id: int, _user: AuthenticatedUser, session: DbSession
) -> Response:
    data = await artwork(session, issue_id, variant_id)
    if not data:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    return Response(data, media_type="image/jpeg", headers=_REVALIDATING_CACHE_HEADERS)


@router.get("/issues/{issue_id}/variants/{key}/cover")
async def get_variant_cover(
    issue_id: int, key: str, _user: AuthenticatedUser, session: DbSession, thumbnail: bool = False
) -> Response:
    queue = active_queue(session.bind)
    data = await variant_artwork.artwork(
        session, issue_id, key, queue.locg if queue else None, thumbnail=thumbnail
    )
    if not data:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    return Response(data, media_type="image/jpeg", headers=_REVALIDATING_CACHE_HEADERS)


@router.get("/issues/{issue_id}/cover")
async def get_issue_cover(
    issue_id: int,
    _user: AuthenticatedUser,
    session: DbSession,
    thumbnail: bool = False,
    full: bool = False,
) -> Response:
    """Serve an issue cover image.

    Resolution order:
    1. ``{series.path}/issue_{number}.{ext}`` (series folder, by issue number)
    2. ``{covers_dir}/{series_id}/issue_{issue_id}.{ext}`` (legacy, by DB ID)
    3. Series cover as fallback
    4. 404
    """
    result = await session.execute(
        select(Issue).options(joinedload(Issue.series)).where(Issue.id == issue_id)
    )
    issue = result.unique().scalar_one_or_none()
    if issue is None:
        raise NotFoundError("Issue", issue_id)

    from pullbox.services.provider_artwork import issue_cover_stem

    stem = issue_cover_stem(issue.issue_number, issue.issue_number_text)
    from pullbox.services.cover_resolver import resolve_covers_dir

    covers_base = await resolve_covers_dir(session)
    sid = issue.series_id

    async def respond(path: Path) -> Response:
        if thumbnail:
            path = await asyncio.to_thread(grid_file, path, covers_base / str(sid), stem)
        return _serve_issue_image(path)

    # 1. Try series folder (by issue number — human-readable, survives DB rebuilds)
    if issue.series and issue.series.path:
        series_path = Path(issue.series.path)
        cover = _find_cover_file(series_path, stem)
        if cover:
            return await respond(cover)

    # 2. Try .covers/ directory (by issue number)
    if issue.series:
        covers_dir = covers_base / str(issue.series_id)
        cover = _find_cover_file(covers_dir, stem)
        if cover:
            if (
                full
                and not thumbnail
                and issue.cover_path == f"/api/v1/issues/{issue_id}/cover"
                and cover == covers_dir / f"{stem}.jpg"
                and (queue := active_queue(session.bind))
                and await asyncio.to_thread(thumbnail_only, cover)
            ):
                await session.rollback()
                if not await queue.ensure(sid, issue_id) or await asyncio.to_thread(
                    thumbnail_only, cover
                ):
                    return Response(status_code=404, headers={"Cache-Control": "no-store"})
            return await respond(cover)

    # 3. Try legacy location (by DB ID)
    settings = get_settings()
    if issue.series and settings.covers_dir != covers_base:
        legacy_dir = settings.covers_dir / str(issue.series_id)
        cover = _find_cover_file(legacy_dir, f"issue_{issue_id}")
        if cover:
            return await respond(cover)

    if (issue.cover_url or (full and not thumbnail)) and (queue := active_queue(session.bind)):
        await session.rollback()
        if await queue.ensure(sid, issue_id):
            existing = _find_cover_file(covers_base / str(sid), stem)
            if existing:
                return await respond(existing)
        return Response(status_code=404, headers={"Cache-Control": "no-store"})

    # 4. Fall back to series cover
    if issue.series:
        if issue.series.path:
            cover = _find_cover_file(Path(issue.series.path), "cover")
            if cover:
                return _serve_issue_image(cover)
        covers_dir = covers_base / str(issue.series_id)
        cover = _find_cover_file(covers_dir, "series")
        if cover:
            return _serve_issue_image(cover)
        if settings.covers_dir != covers_base:
            legacy_dir = settings.covers_dir / str(issue.series_id)
            cover = _find_cover_file(legacy_dir, "series")
            if cover:
                return _serve_issue_image(cover)

    # 5. No cover found
    return Response(status_code=404)
