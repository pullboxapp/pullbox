"""Shared display names for known genres. An unknown genre is still valid."""

from collections.abc import Iterable

GENRES = (
    "Action",
    "Action/Adventure",
    "Adventure",
    "Anthropomorphic-Funny Animals",
    "Biography",
    "Comedy",
    "Crime",
    "Detective-Mystery",
    "Drama",
    "Fantasy",
    "Historical",
    "Horror",
    "Horror-Suspense",
    "Humor",
    "Literature",
    "Military",
    "Mystery",
    "Noir",
    "Nonfiction",
    "Romance",
    "Satire-Parody",
    "Science Fiction",
    "Sports",
    "Superhero",
    "Teen",
    "Thriller",
    "War",
    "Western",
)
GENRE_NAMES = {
    **{label.casefold(): label for label in GENRES},
    "super-hero": "Superhero",
    "sci-fi": "Science Fiction",
    "non-fiction": "Nonfiction",
}


def genre_name(label: str) -> str:
    return GENRE_NAMES.get(label.casefold(), label)


def normalize_genres(labels: Iterable[str]) -> tuple[str, ...]:
    """Collapse known aliases in first-seen order, never split a compound label."""
    return tuple(dict.fromkeys(genre_name(label) for label in labels))
