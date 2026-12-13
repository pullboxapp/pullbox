"""Interactive operator boundary for the local descriptive editor."""

from fastapi import APIRouter, HTTPException, Request

from pullbox.api.deps import DbSession, InteractiveOperatorUser, Settings
from pullbox.schemas.metadata_sources import Comparison, ProviderStoryArcRead, SourceStatus
from pullbox.schemas.story_arc_editor import ArcEditorPatch, ArcEditorState
from pullbox.services.metadata_arc_baselines import PUBLICATION_FIELDS
from pullbox.services.metadata_baselines import MetadataBaselineConflictError
from pullbox.services.story_arc_editor_sources import compare_arc_sources
from pullbox.services.story_arc_metadata_editor import FIELDS, arc_metadata_editor
from pullbox.services.story_arc_service import StoryArcConflictError, StoryArcNotFoundError

router = APIRouter()
PATH = "/story-arcs/{arc_id}/metadata-editor"


async def _editor(
    session: DbSession,
    arc_id: int,
    patch: ArcEditorPatch | None,
    profiles: tuple[ProviderStoryArcRead, ...] = (),
) -> ArcEditorState:
    try:
        state = await arc_metadata_editor(session, arc_id, patch, profiles=profiles)
        if patch is not None:
            await session.commit()
        return state
    except StoryArcNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (StoryArcConflictError, MetadataBaselineConflictError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(
            422, "The saved metadata could not be validated. No changes were saved."
        ) from exc


@router.get(PATH, include_in_schema=False)
async def read_editor(
    arc_id: int, session: DbSession, _user: InteractiveOperatorUser
) -> ArcEditorState:
    return await _editor(session, arc_id, None)


@router.patch(PATH, include_in_schema=False)
async def save_editor(
    arc_id: int, patch: ArcEditorPatch, session: DbSession, _user: InteractiveOperatorUser
) -> ArcEditorState:
    return await _editor(session, arc_id, patch)


@router.get(PATH + "/sources", include_in_schema=False)
@router.post(PATH + "/sources", include_in_schema=False)
async def editor_sources(
    request: Request,
    arc_id: int,
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
) -> Comparison:
    try:
        return await compare_arc_sources(
            session,
            arc_id,
            remote=request.method == "POST",
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
        )
    except StoryArcConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, "Check the provider links before comparing values.") from exc


@router.post(PATH + "/refresh", include_in_schema=False)
async def refresh_editor(
    arc_id: int, session: DbSession, _user: InteractiveOperatorUser, settings: Settings
) -> ArcEditorState:
    before = await _editor(session, arc_id, None)
    try:
        profiles: list[ProviderStoryArcRead] = []
        comparison = await compare_arc_sources(
            session,
            arc_id,
            remote=True,
            refresh_profiles=profiles,
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
        )
        sources = [
            row for row in comparison.sources if row.status == SourceStatus.OK and row.values
        ]
        if not sources:
            raise HTTPException(
                409,
                "No linked provider returned Story Arc details. Check Metadata settings and retry.",
            )
        changes: dict[str, str] = {}
        selections = {}
        for field in FIELDS:
            if field in before.protected_fields or (field == "title" and before.title_locked):
                continue
            for row in sources:
                if (value := row.values.get(field)) and field in row.proofs:
                    if value != getattr(before, field):
                        changes[field] = value
                        selections[field] = {"source": row.source, "proof": row.proofs[field]}
                    break
        profiles = [
            profile
            for profile in profiles
            if any(getattr(profile, key) is not None for key in PUBLICATION_FIELDS)
        ]
        if not changes and not profiles:
            return before
        patch = ArcEditorPatch.model_validate(
            {
                "expected_revision": before.revision,
                **changes,
                "selections": selections,
                "protection": {field: False for field in changes},
            }
        )
    except StoryArcConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, "Check the provider links before refreshing.") from exc
    return await _editor(session, arc_id, patch, tuple(profiles))
