"""Interactive operator boundary for the local descriptive editor."""

from fastapi import APIRouter, HTTPException

from pullbox.api.deps import DbSession, InteractiveOperatorUser
from pullbox.schemas.story_arc_editor import ArcEditorPatch, ArcEditorState
from pullbox.services.metadata_baselines import MetadataBaselineConflictError
from pullbox.services.story_arc_metadata_editor import arc_metadata_editor
from pullbox.services.story_arc_service import StoryArcConflictError, StoryArcNotFoundError

router = APIRouter()
PATH = "/story-arcs/{arc_id}/metadata-editor"


async def _editor(session: DbSession, arc_id: int, patch: ArcEditorPatch | None) -> ArcEditorState:
    try:
        state = await arc_metadata_editor(session, arc_id, patch)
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
