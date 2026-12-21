"""Reviewed publisher pairs, not global aliases for either organization."""

from dataclasses import dataclass

from pullbox.core.publisher_names import PublisherNames, key


@dataclass(frozen=True)
class CatalogPublisher:
    title: str
    year: int | None
    publisher_id: int
    name: str
    group: tuple[int, str] | None = None


@dataclass(frozen=True)
class PublisherPair:
    comicvine: str
    parent: str
    imprint: str
    group_id: int | None


# (Comic Vine publisher ID, GCD publisher ID). A missing GCD group ID is
# deliberately review-only: the publisher's own brand is not a distinct imprint.
PAIRS = {
    (1971, 2547): PublisherPair("Archaia", "BOOM! Studios", "Archaia", 5067),
    (767, 1977): PublisherPair("Top Shelf", "IDW Publishing", "Top Shelf Productions", 5470),
    (5420, 9116): PublisherPair(
        "Storm King Comics", "Storm King Productions", "Storm King Comics", None
    ),
}


def is_imprint_label(names: PublisherNames, publisher: str, imprint: str, incoming: str) -> bool:
    """Only a previously normalized pair may disambiguate a later refresh."""
    return any(
        pair.group_id
        and names.same(publisher, pair.parent)
        and key(imprint) == key(pair.imprint)
        and key(incoming) in {key(pair.comicvine), key(pair.imprint)}
        for pair in PAIRS.values()
    )


def reviewed_pair(
    cv: CatalogPublisher, gcd: CatalogPublisher, names: PublisherNames
) -> PublisherPair | None:
    pair = PAIRS.get((cv.publisher_id, gcd.publisher_id))
    if (
        not pair
        or key(cv.name) != key(pair.comicvine)
        or not names.same(gcd.name, pair.parent)
        or not PublisherNames().same(gcd.name, pair.parent)
        or key(names.split(cv.name)[0]) != key(pair.comicvine)
        or key(names.split(pair.parent)[0]) != key(pair.parent)
    ):
        return None
    return pair


def review_reason(
    pair: PublisherPair | None,
    cv: CatalogPublisher,
    gcd: CatalogPublisher,
    title: str,
    year: int | None,
) -> str:
    if not pair:
        return "The catalogs list different publishers without a verified imprint relationship."
    if not pair.group_id:
        return "GCD groups the cover label under the publisher itself, not a separate imprint."
    if (
        not year
        or cv.year != year
        or gcd.year != year
        or not key(title)
        or key(cv.title) != key(title)
        or key(gcd.title) != key(title)
    ):
        return "The series titles or start years do not agree in both catalogs."
    if not gcd.group or gcd.group[0] != pair.group_id or key(gcd.group[1]) != key(pair.imprint):
        return "GCD does not confirm the same imprint under this publisher for every base issue."
    return ""
