"""Issue title evidence from classified provider contents, not flattened title lists."""

import re
from collections.abc import Sequence

from pullbox.core.content_classification import gcd_kind, locg_kind
from pullbox.core.publication import comicvine_label
from pullbox.schemas.metadata_catalog import LocgContent
from pullbox.schemas.metadata_sources import IndexedContent


def eligible_story_title(value: str | None) -> str | None:
    """Screen a fallback only; never change the story or an explicit issue title."""
    title = (value or "").strip()
    if (
        not title
        or not title.isprintable()
        or title.casefold() in {"untitled", "[untitled]", "(untitled)"}
    ):
        return None
    if ":" not in title and comicvine_label(title):
        return None
    return title


def single_story_title(entries: Sequence[IndexedContent] | None) -> str | None:
    # Count before inspecting titles: an untitled second comic is still ambiguous.
    story = None
    for entry in entries or ():
        classify = locg_kind if isinstance(entry, LocgContent) else gcd_kind
        kind = classify(entry.content_type)
        if kind == "unclassified":
            return None
        if kind == "story":
            if story is not None:
                return None
            story = entry
    if story is None or story.title_inferred:
        return None
    title = eligible_story_title(story.title)
    # A linked original can be listed by its issue reference instead of a story name.
    if (
        isinstance(story, LocgContent)
        and story.related_issue_external_id
        and title
        and re.search(r"(?:^|\s)#\d+(?:\.\d+)?[a-zA-Z]?$", title)
    ):
        return None
    return title
