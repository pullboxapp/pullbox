"""Issue title evidence from classified provider contents, not flattened title lists."""

from collections.abc import Sequence

from pullbox.core.content_classification import gcd_kind, locg_kind
from pullbox.schemas.metadata_catalog import LocgContent
from pullbox.schemas.metadata_sources import IndexedContent


def is_main_story(entry: IndexedContent) -> bool:
    classify = locg_kind if isinstance(entry, LocgContent) else gcd_kind
    return classify(entry.content_type) == "story"


def single_story_title(entries: Sequence[IndexedContent] | None) -> str | None:
    # Count before inspecting titles: an untitled second comic is still ambiguous.
    stories = [entry for entry in entries or () if is_main_story(entry)]
    if len(stories) != 1 or stories[0].title_inferred:
        return None
    title = (stories[0].title or "").strip()
    return title if title and title.isprintable() else None
