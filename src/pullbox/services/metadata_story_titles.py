"""Issue title evidence from classified provider contents, not flattened title lists."""

from collections.abc import Sequence

from pullbox.schemas.metadata_catalog import LocgContent
from pullbox.schemas.metadata_sources import IndexedContent


def is_main_story(entry: IndexedContent) -> bool:
    if isinstance(entry, LocgContent):
        return entry.content_kind == "story"
    return entry.content_type.casefold() in {"comic story", "story", "text story", "prose"}


def single_story_title(entries: Sequence[IndexedContent] | None) -> str | None:
    # Count occurrences first: an untitled second story or a repeated name is still an anthology.
    stories = [entry for entry in entries or () if is_main_story(entry)]
    if len(stories) != 1 or stories[0].title_inferred:
        return None
    title = (stories[0].title or "").strip()
    return title if title and title.isprintable() else None
