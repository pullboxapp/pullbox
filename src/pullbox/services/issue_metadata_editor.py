"""Issue-only field inventory and corrections on an independently bound archive."""

import hashlib
import json
from datetime import UTC, date, datetime
from typing import Literal, cast
from xml.etree.ElementTree import Element

from pydantic import ValidationError

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.archive_metadata_fields import (
    archive_issue_title,
    comicinfo_credits_match,
    xml_credits,
)
from pullbox.core.catalog_page_count import parse_catalog_pages
from pullbox.core.comicinfo_text import (
    COMICINFO_ONLY_TAGS,
    FLAG_CHOICES,
    METRON_ONLY_TAGS,
    SINGLE_DOCUMENT,
    descriptive_text,
    embedded_comicinfo_value,
    selectable_single_line,
)
from pullbox.core.featured_names import ResourceIds, cast_names
from pullbox.core.genres import normalize_genres
from pullbox.core.issue_barcodes import (
    BARCODE_HELP,
    NATIVE_BARCODES,
    NativeBarcode,
    barcode_gtin,
    native_kind,
)
from pullbox.core.issue_community_rating import (
    RATING_HELP,
    RATING_LOCKED,
    annotated_rating,
    embedded_score,
    shared_score,
)
from pullbox.core.issue_notes import UneditableNotesError, document_notes, safe_notes_prose
from pullbox.core.issue_summary import SummaryType
from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.core.metadata_plain_text import plain_description
from pullbox.core.metroninfo import MAX_METRONINFO_FIELD_LENGTH
from pullbox.core.publication import (
    PHYSICAL_LABELS,
    PUBLICATION_FIELDS,
    PUBLICATION_OPTIONS,
    normalize,
    publication_choice,
)
from pullbox.core.publication_colors import (
    COLOR_OPTIONS,
    FLAG_COLORS,
    comicinfo_flag,
    interior_color,
)
from pullbox.core.publication_dimensions import normalize_dimensions
from pullbox.core.publication_frequency import normalize_frequency
from pullbox.core.publication_stock import STOCK_OPTIONS, stock_choice
from pullbox.schemas.issue_metadata_editor import (
    EDITOR_XML_FIELDS,
    ISSUE_EDITOR_FIELDS,
    LIBRARY_ONLY_FIELDS,
    STRUCTURED_ISSUE_FIELDS,
    EditableIssueField,
    EditorXmlField,
    IssueMetadataEdit,
    IssueMetadataEditorField,
    IssueMetadataEditorOption,
    IssueMetadataEditorReview,
    ManagedIssueReview,
)
from pullbox.schemas.metadata_issue_arcs import IssueArcEntry, comicinfo_arcs
from pullbox.schemas.metadata_issue_links import IssueWebLink
from pullbox.schemas.metadata_issue_prices import (
    IssuePriceEntry,
    parse_cover_prices,
    project_prices,
    with_markets,
    xml_prices_match,
)
from pullbox.schemas.metadata_issue_universes import IssueUniverseEntry
from pullbox.schemas.metadata_labels import (
    LABEL_XML_PATHS,
    MAX_ISSUE_CHARACTERS,
    METRON_TITLE_LISTS,
    normalize_keywords,
    selectable_labels,
)
from pullbox.schemas.metadata_snapshot import (
    EXACT_XML_RATINGS,
    ContentRating,
    EmbeddedDocument,
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    RetainedCast,
    SharedAgeRating,
    field_domain,
    selectable_imprint,
)
from pullbox.schemas.metadata_sources import EditorSource, FeaturedChoice, StructuredRows
from pullbox.schemas.publication import PublicationRead
from pullbox.services.archive_metadata_links import DocumentLinks
from pullbox.services.archive_metadata_preservation import (
    ArchiveMetadataRenderError,
    editor_arc_value,
    embedded_labels,
    embedded_metron_titles,
    embedded_prices,
    embedded_universes,
    metron_simple_text,
    preserved_roots,
)
from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
from pullbox.services.issue_inheritance import IssueDefault, issue_defaults
from pullbox.services.metadata_editions import EDITION_LABELS
from pullbox.services.metadata_editor_origins import (
    choice_proof,
    choice_text,
    featured_choices,
    locg_links,
    retained_source,
    saved_field_sources,
    verified_selection,
)
from pullbox.services.metadata_series_refresh_state import (
    ISSUE_FIELDS,
    SERIES_FIELDS,
    SeriesRefreshState,
)

EDITABLE_FIELDS = {
    "web_links": ("Reference links", "links"),
    "title": ("Title", "text"),
    "description": ("Summary", "textarea"),
    "review": ("Review", "textarea"),
    "scan_information": ("Scan information", "textarea"),
    "main_character_or_team": ("Main character or team", "text"),
    "series_groups": ("Series groups", "textarea"),
    "alternate_series": ("Alternate series", "text"),
    "alternate_number": ("Number in alternate series", "text"),
    "alternate_count": ("Total in alternate series", "text"),
    "alternative_number": ("Alternative issue number", "text"),
    "collection_title": ("Collection title", "text"),
    "reprints": ("Reprints", "textarea"),
    "story_titles": ("Story titles", "textarea"),
    "universes": ("Universes", "universes"),
    "prices": ("Cover prices", "prices"),
    "isbn": ("ISBN", "text"),
    "upc": ("UPC", "text"),
    "gtin": ("ComicInfo barcode (GTIN)", "text"),
    "manga_volume": ("Manga volume", "text"),
    "black_and_white": ("Black and white", "text"),
    "manga": ("Manga", "text"),
    "notes": ("Notes", "textarea"),
    "cover_date": ("Cover date", "date"),
    "store_date": ("Store date", "date"),
    "credits": ("Creator credits", "credits"),
    "age_rating": ("Age rating", "text"),
    "community_rating": ("Community rating", "text"),
    "imprint": ("Imprint", "text"),
    "story_arcs": ("Story arcs", "arcs"),
    **{name: (name.capitalize(), "textarea") for name in LABEL_XML_PATHS},
}

FIELD_HELP = {
    "store_date": "Written to MetronInfo.xml only. The cover date is unchanged.",
    "web_links": "Verified issue pages update automatically. You can add other links and "
    "choose a primary.",
    **BARCODE_HELP,
    **{
        key: f"MetronInfo.xml: {BARCODE_HELP[key]} If ComicInfo already uses this number, "
        "the preview updates it there too."
        for key in NATIVE_BARCODES
    },
    "prices": "MetronInfo.xml stores the country and amount. A country can appear more than once.",
    "story_titles": "One title per line in reading order. This list syncs to MetronInfo.xml "
    "without changing the issue title, indexed stories, credits or appearances. "
    "Only unchanged titles keep their XML IDs.",
    "universes": "MetronInfo.xml only. A name can appear with different designations. "
    "Reordering keeps IDs; new or changed name/designation pairs get no ID.",
    "reprints": "MetronInfo.xml only. Enter one reprint per line; commas belong to the title. "
    "Reordering keeps each retained entry's ID. New or renamed entries receive no ID.",
    "collection_title": "MetronInfo.xml only. The collection this book belongs to. "
    "This does not rename the issue, its stories, or its tracked series.",
    "manga_volume": "MetronInfo.xml only. A volume label for this book, such as 007-B. "
    "This does not change the series volume, issue number, or reading direction.",
    "alternate_series": "ComicInfo.xml only. A second series or crossover for this book. "
    "Review its number and total separately; the tracked series stays the same.",
    "alternate_number": "ComicInfo.xml only. This book's position in the alternate series. "
    "Letters and leading zeros are preserved.",
    "alternate_count": "ComicInfo.xml only. Number of books in the alternate series. "
    "Use -1 for unknown, or Clear value to remove the tag.",
    "alternative_number": "A secondary issue number, including legacy numbering across "
    "series relaunches. Only MetronInfo.xml has an equivalent field.",
    "main_character_or_team": "ComicInfo.xml only. One featured name, not a cast list.",
    "series_groups": "ComicInfo.xml only. One group per line. Changing these labels "
    "does not move the issue or change its tracked series.",
    "black_and_white": "ComicInfo.xml only. Clear removes the tag; Unknown writes Unknown.",
    "manga": "ComicInfo.xml only. Yes (right to left) records the reading direction of the book. "
    "It does not change your reader settings, page order, or the Metron manga volume.",
    "review": "ComicInfo.xml only. This is the reader's review, not the issue summary.",
    "scan_information": "ComicInfo.xml only. Scanner credits and scan details do not change Notes.",
    "notes": "Only the note text changes. Identity markers stay in their original XML document.",
    "story_arcs": "This edits the comic, not tracked arcs or their reading order. "
    "Positions are optional. If any are blank, only MetronInfo can store the known positions.",
    **{
        name: "One entry per line. Existing names keep their Metron IDs; new or renamed entries "
        "get no ID."
        for name in LABEL_XML_PATHS
    },
    "age_rating": "Only ratings with the same label in both formats are offered. "
    "Clear removes the rating; Unknown writes a rating of Unknown.",
    "imprint": "Changes this issue only. The series publisher stays the same. "
    "A renamed imprint does not inherit the previous imprint's ID.",
    "credits": "Keep original names and roles to preserve existing Metron IDs.",
}


class IssueMetadataEditError(ValueError):
    """A safe field-specific validation message without echoing submitted values."""


def display_editor_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, ContentRating):
        return value.label
    if isinstance(value, tuple):
        if value and isinstance(value[0], (IssueUniverseEntry, IssuePriceEntry, IssueWebLink)):
            return "\n".join(e.label() for e in value)
        if value and isinstance(value[0], IssueArcEntry):
            return "\n".join(
                f"{e.name} (position {e.position})" if e.position is not None else e.name
                for e in value
            )
        if all(isinstance(item, str) for item in value):
            return "\n".join(value)
        return "\n".join(f"{item.name} | {item.role}" for item in value)
    return value.isoformat() if isinstance(value, date) else str(value)


def _selectable(field: str, value: object) -> bool:
    if field in BARCODE_HELP:
        return value is None or barcode_gtin(field, value) is not None
    if field in {
        "main_character_or_team",
        "alternate_series",
        "alternate_number",
        "alternative_number",
    }:
        return selectable_single_line(value)
    if field in {"collection_title", "manga_volume"}:
        return selectable_single_line(value, limit=MAX_METRONINFO_FIELD_LENGTH)
    if field == "alternate_count":
        return value is None or isinstance(value, int)
    if field in FLAG_CHOICES:
        return value is None or value in FLAG_CHOICES[field]
    if field == "community_rating":
        return value is None or shared_score(value) is not None
    if field in LABEL_XML_PATHS or field == "series_groups" or field in METRON_TITLE_LISTS:
        return selectable_labels(
            value,
            metron_titles=field in METRON_TITLE_LISTS,
            characters=field == "characters",
            places_or_teams=field in ("teams", "locations"),
        )
    if field in {"story_arcs", "universes", "prices"}:
        return not isinstance(value, str)
    if field == "imprint":
        return selectable_imprint(value)
    return field != "age_rating" or value is None or value in EXACT_XML_RATINGS


def _score_help(count: str, *, reviewed: bool, keeps_average: bool) -> str:
    if not count:
        return RATING_HELP
    votes = f" of {count} vote{'s' if count != '1' else ''}" if len(count) <= 16 else ""
    if reviewed:
        action = "keeps" if keeps_average else "removes"
        return f"{RATING_HELP} This edit {action} the count{votes} in MetronInfo."
    return (
        f"{RATING_HELP} Changing or clearing the MetronInfo average also removes the count{votes}."
    )


def _native_choice(
    key: NativeBarcode,
    review: IssueMetadataEditorReview,
    embedded: dict[str, object],
    proposed: dict[str, object],
) -> str | None:
    edit = review.edits.get(key)
    return barcode_gtin(
        key, proposed.get(key) if edit and edit.source != "reset" else embedded.get(key)
    )


def _mirrored_edit(
    original: object,
    embedded: dict[str, object],
    proposed: dict[str, object],
    review: IssueMetadataEditorReview,
) -> IssueMetadataEdit | None:
    gtin = barcode_gtin("gtin", original)
    if not gtin or (key := native_kind(gtin)) is None:
        return None
    old = barcode_gtin(key, embedded.get(key))
    if not old or old.zfill(14) != gtin.zfill(14):
        return None
    new = _native_choice(key, review, embedded, proposed)
    if old == new:
        return None
    return (
        IssueMetadataEdit(source="custom", value=new) if new else IssueMetadataEdit(source="clear")
    )


def structured_rows(value: object) -> StructuredRows | None:
    if (
        isinstance(value, tuple)
        and value
        and isinstance(value[0], (IssueWebLink, IssueArcEntry, IssueUniverseEntry))
    ):
        return [entry.model_dump(mode="json") for entry in value]
    return None


def _choice_value(value: object) -> str:
    return choice_text(display_editor_value(value), structured_rows(value))


def _edit_observed_at(
    field: str, edit: IssueMetadataEdit, previous: FieldOrigin | None
) -> datetime:
    if field == "community_rating" and previous and edit.source in {"library", "reset"}:
        return previous.observed_at
    return datetime.now(UTC)


def _selected_votes(
    field: str, edit: IssueMetadataEdit, previous: FieldOrigin | None, file_count: int | None = None
) -> int | None:
    if field != "community_rating":
        return None
    if edit.selection:
        return edit.selection.rating_count
    if edit.source == "MetronInfo.xml":
        return file_count
    if previous and edit.source in {"library", "reset"}:
        return previous.rating_count
    return None


def _retained_cast(
    edit: IssueMetadataEdit,
    previous: FieldOrigin | None,
    original: tuple[str, ...] | None,
    current: object,
) -> RetainedCast | None:
    if not previous:
        return None
    if edit.source in {"library", "reset"}:
        return previous.retained_cast
    if edit.selection or edit.source != "custom" or not original or not isinstance(current, tuple):
        return None
    if previous.field == "characters" and not edit.cast:
        return None
    if current == original and (edit.cast or edit.subjects):
        return previous.retained_cast
    old = previous.retained_cast
    source = old.source if old else retained_source(previous)
    if source not in ("locg", "comicvine_api", "metron_api", "gcd_local"):
        return None
    labels = old.names if old else original
    refs = old.resource_ids if old else previous.resource_ids
    by_name = dict(zip(labels, refs or (None,) * len(labels), strict=True))
    names = tuple(n for n in current if n in by_name)
    if not names:
        return None
    keys = tuple(by_name[n] for n in names)
    return RetainedCast.model_validate(
        dict(source=source, names=names, resource_ids=keys if any(keys) else ())
    )


def _world_ids(
    edit: IssueMetadataEdit, previous: FieldOrigin | None, original: object, current: object
) -> tuple[ResourceIds, Literal["metron_api", "gcd_local"] | None]:
    if edit.selection:
        return edit.selection.resource_ids, None
    if not previous or not previous.resource_ids:
        return (), None
    if edit.source in {"library", "reset"} or (edit.subjects and current == original):
        return previous.resource_ids, previous.retained_world_source
    if edit.source != "custom" or not isinstance(original, tuple) or not isinstance(current, tuple):
        return (), None
    # A designation is part of the key. A moved entry keeps its ID; a renamed one does not.
    by_pair = dict(zip(original, previous.resource_ids, strict=True))
    ids = tuple(by_pair.get(pair) for pair in current)
    source = previous.retained_world_source or previous.copied_from
    if not any(ids) or source not in ("metron_api", "gcd_local"):
        return (), None
    return ids, "metron_api" if source == "metron_api" else "gcd_local"


def _selected_ids(
    edit: IssueMetadataEdit, previous: FieldOrigin | None, *, same_cast: bool = False
) -> ResourceIds:
    if edit.selection:
        return edit.selection.resource_ids
    if previous and (edit.source in {"library", "reset"} or same_cast):
        return previous.resource_ids
    return ()


def issue_edit_source(
    state: SeriesRefreshState, field: str, edit: IssueMetadataEdit, previous: FieldOrigin | None
) -> EditorSource | None:
    if edit.selection:
        member = state.issues[0]
        choice = _choice_value(edit.value)
        if field == "interior_color" and edit.selection.source == "ComicInfo.xml":
            # The proof signs the original XML flag, not the displayed palette.
            flag = comicinfo_flag(choice)
            if not flag or FLAG_COLORS[flag] != choice:
                raise IssueMetadataEditError("ComicInfo.xml does not specify that interior color.")
            field, choice = "black_and_white", flag.value
        try:
            return verified_selection(
                edit.selection,
                MetadataEntityKind.ISSUE,
                member.local_id,
                field,
                choice,
                member.identities,
                state.series.identities,
                series_links=locg_links(state) if edit.selection.source == "locg" else (),
            )
        except ValueError as exc:
            raise IssueMetadataEditError(str(exc)) from exc
    if edit.subjects:
        names = custom_issue_value(field, edit.value) if isinstance(edit.value, str) else edit.value
        if names == getattr(state.issues[0].values, field):
            return retained_source(previous)
    if (
        field == "characters"
        and edit.cast
        and isinstance(edit.value, str)
        and custom_issue_value(field, edit.value) == state.issues[0].values.characters
    ):
        return retained_source(previous)
    if field == "credits" and edit.billing and isinstance(edit.value, str):
        member = state.issues[0]
        if (
            member.baseline
            and member.values.credits == member.baseline.values.credits
            and custom_issue_value("credits", edit.value) == member.values.credits
        ):
            # Selecting a profile is not an edit to the name or roles.
            return retained_source(previous)
    if edit.source in {"library", "reset"}:
        return retained_source(previous)
    if edit.source in ("ComicInfo.xml", "MetronInfo.xml"):
        return edit.source
    return None


def issue_library_revision(state: SeriesRefreshState) -> str:
    """Bind a draft to the saved issue, including edits made outside the editor."""
    from pullbox.services.genre_inheritance import inherited_genres
    from pullbox.services.label_inheritance import inherited_keywords

    member = state.issues[0]
    payload = (
        state.series.local_id,
        state.series.event_id,
        state.series.values.publisher,
        member.local_id,
        member.baseline_revision,
        member.event_id,
        member.values.model_dump(mode="json"),
        [(ref.namespace, ref.external_id, status, rev) for ref, status, rev in member.claims],
    )
    genres = inherited_genres(state)
    keywords = inherited_keywords(state)
    revision: tuple[object, ...] = (*payload, genres.source, genres.names) if genres else payload
    if member.tracked_chapters:
        revision = (*revision, [c.model_dump() for c in member.tracked_chapters])
    if keywords:
        revision = (*revision, "keywords", keywords.source, keywords.names)
    return hashlib.sha256(json.dumps(revision, sort_keys=True).encode()).hexdigest()


def custom_issue_value(field: str, text: str) -> object:
    if field == "dimensions":
        if size := normalize_dimensions(text):
            return size
        raise IssueMetadataEditError(
            "Choose a named size or enter width x height in inches, cm or mm, "
            "such as 6 5/8 x 10 3/16 in."
        )
    if field == "volume_number":
        if not (text.isascii() and text.isdecimal() and len(text) <= 6 and int(text) > 0):
            raise IssueMetadataEditError("Enter a volume number from 1 to 999999.")
        return int(text)
    if field in COLOR_OPTIONS:
        if text not in COLOR_OPTIONS[field]:
            raise IssueMetadataEditError("Choose a recognized publication color.")
        return text
    if field in PUBLICATION_OPTIONS:
        if text not in PUBLICATION_OPTIONS[field]:
            raise IssueMetadataEditError("Choose a recognized publication detail.")
        return text
    if field == "description_kind":
        try:
            return SummaryType(text)
        except ValueError:
            raise IssueMetadataEditError(
                "Choose Synopsis or Publisher solicitation for the summary type."
            ) from None
    if field in EDITION_LABELS or field in PHYSICAL_LABELS or field == "distributor_sku":
        try:
            label_value = getattr(MetadataValues.model_validate({field: text}), field)
        except ValidationError:
            label = (
                "Distributor SKU"
                if field == "distributor_sku"
                else field.replace("_", " ").capitalize()
            )
            limit = 40 if field == "distributor_sku" else 255
            raise IssueMetadataEditError(
                f"{label} must be one printable line of up to {limit} characters."
            ) from None
        if field in STOCK_OPTIONS:
            if choice := stock_choice(field, text):
                return choice
            raise IssueMetadataEditError(f"Choose a recognized {field.replace('_', ' ')}.")
        return label_value
    if field == "alternative_number" and (not text or text.strip() != text):
        raise IssueMetadataEditError("Enter an alternative issue number without outer spaces.")
    if field == "foc_date":
        try:
            cutoff = date.fromisoformat(text)
            if cutoff.isoformat() != text:
                raise ValueError
            return cutoff
        except ValueError:
            raise IssueMetadataEditError(
                "Enter a valid final order cutoff date (YYYY-MM-DD)."
            ) from None
    if field == "publication_frequency":
        try:
            return MetadataValues(
                publication_frequency=normalize_frequency(text)
            ).publication_frequency
        except ValidationError:
            raise IssueMetadataEditError(
                "Enter a publication frequency of up to 255 printable characters on one line."
            ) from None
    if field == "indicia_publisher":
        try:
            return MetadataValues(indicia_publisher=text).indicia_publisher
        except ValidationError:
            raise IssueMetadataEditError(
                "Enter one indicia publisher of up to 255 printable characters."
            ) from None
    if field == "keywords":
        try:
            return normalize_keywords(text)
        except ValueError:
            raise IssueMetadataEditError(
                "Enter up to 128 distinct keywords, one per line. "
                "Use up to 255 printable characters per keyword."
            ) from None
    if field == "cover_brands":
        try:
            return MetadataValues(cover_brands=tuple(text.split("\n"))).cover_brands
        except ValidationError:
            raise IssueMetadataEditError(
                "Enter up to 128 distinct cover brands, one per line. "
                "Use up to 255 printable characters per name."
            ) from None
    if field == "publication_date":
        try:
            return MetadataValues(publication_date=text).publication_date
        except ValidationError:
            raise IssueMetadataEditError(
                "Enter a valid publication date (YYYY, YYYY-MM, YYYY-MM-DD) "
                "or a printed label of up to 255 characters."
            ) from None
    if field == "prices":
        try:
            return parse_cover_prices(text)
        except ValueError:
            raise IssueMetadataEditError(
                "Enter one price per line, such as 3.99 USD or 4.99 CAD. "
                "Use a valid currency code and a matching country."
            ) from None
    if field == "age_rating" and text not in EXACT_XML_RATINGS:
        raise IssueMetadataEditError("Use Edit metadata to choose a mapped age classification.")
    if field == "content_rating":
        try:
            return ContentRating(label=text)
        except ValidationError:
            raise IssueMetadataEditError(
                "Enter one printable rating of up to 128 characters."
            ) from None
    if not text.strip():
        raise IssueMetadataEditError(
            f"Enter a {EDITABLE_FIELDS[field][0].lower()} or choose Clear value."
        )
    if any(ord(c) < 32 and c not in "\n\r\t" for c in text):
        raise IssueMetadataEditError(
            f"{EDITABLE_FIELDS[field][0]} contains unsupported control characters."
        )
    value: object = text
    if field in {"description", "title", "notes"}:
        # Use the text that both XML readers will return on the next preview.
        value = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if field == "notes" and not safe_notes_prose(value):
            raise IssueMetadataEditError(
                "Enter Notes as plain text of up to 4096 characters, without identity markers "
                "or legacy retailer references."
            )
    elif field in BARCODE_HELP:
        if not barcode_gtin(field, text):
            raise IssueMetadataEditError(BARCODE_HELP[field])
    elif field in FLAG_CHOICES:
        if text not in FLAG_CHOICES[field]:
            raise IssueMetadataEditError(
                f"Choose a listed {EDITABLE_FIELDS[field][0]} value or clear it."
            )
    elif field == "alternate_count":
        try:
            value = embedded_comicinfo_value("alternate_count", text)
        except ValueError:
            value = None
        if not isinstance(value, int):
            raise IssueMetadataEditError(
                "Enter a whole number from 0 to 2147483647 or -1 for unknown."
            )
    elif field in SINGLE_DOCUMENT and field != "series_groups" and field not in METRON_TITLE_LISTS:
        try:
            value = descriptive_text(text)
        except ValueError as exc:
            raise IssueMetadataEditError(f"{EDITABLE_FIELDS[field][0]}: {exc}") from None
    elif field == "community_rating":
        if shared_score(text) is None:
            raise IssueMetadataEditError(RATING_HELP)
    elif field == "page_count":
        try:
            return parse_catalog_pages(text)
        except ValueError:
            raise IssueMetadataEditError(
                "Enter 0 to 1000000 pages with up to three decimal places. "
                "Add ? for an uncertain count."
            ) from None
    elif field in LABEL_XML_PATHS or field == "series_groups" or field in METRON_TITLE_LISTS:
        value = tuple(line.strip() for line in text.split("\n") if line.strip())
        if field in METRON_TITLE_LISTS:
            if not selectable_labels(value, metron_titles=True):
                raise IssueMetadataEditError(
                    f"Enter up to 128 distinct {EDITABLE_FIELDS[field][0].lower()}, one per line, "
                    f"with no more than {MAX_METRONINFO_FIELD_LENGTH} characters per entry."
                )
        elif field == "characters":
            if not selectable_labels(value, characters=True):
                raise IssueMetadataEditError(
                    f"Enter up to {MAX_ISSUE_CHARACTERS} distinct character names, one per line, "
                    "with up to 255 characters each."
                )
        elif field in ("teams", "locations"):
            if not selectable_labels(value, places_or_teams=True):
                raise IssueMetadataEditError(
                    f"Enter up to 128 distinct {field}, one per line, "
                    "with up to 255 characters each."
                )
        elif not selectable_labels(value):
            raise IssueMetadataEditError(
                f"Enter up to 128 distinct {field.replace('_', ' ')}, one per line, with no commas "
                "and no more than 255 characters per entry."
            )
    elif field == "imprint" and not selectable_imprint(text):
        raise IssueMetadataEditError(
            "Enter up to 255 printable characters on one line, without surrounding spaces."
        )
    elif field == "credits":
        credits = []
        for line in text.splitlines():
            if not line.strip():
                continue
            name, separator, role = line.rpartition("|")
            if not separator or not name.strip():
                raise IssueMetadataEditError(
                    "Enter each credit as Name | Role, one creator per line."
                )
            credits.append({"name": name.strip(), "role": role.strip()})
        value = credits
    try:
        parsed = getattr(MetadataValues.model_validate({field: value}), field)
        return normalize_genres(parsed) if field == "genres" and parsed else parsed
    except ValidationError:
        if field in BARCODE_HELP:
            raise IssueMetadataEditError(BARCODE_HELP[field]) from None
        if field in {"collection_title", "manga_volume"}:
            raise IssueMetadataEditError(
                f"Enter {EDITABLE_FIELDS[field][0].lower()} as one printable line "
                f"of up to {MAX_METRONINFO_FIELD_LENGTH} characters."
            ) from None
        if field == "series_groups":
            raise IssueMetadataEditError(
                "Use series group names without comic identifiers."
            ) from None
        if field == "main_character_or_team":
            raise IssueMetadataEditError(
                "Use one printable name of up to 255 characters."
            ) from None
        raise IssueMetadataEditError(
            f"Enter a valid {EDITABLE_FIELDS[field][0].lower()}."
        ) from None


def _pinned_default(
    state: SeriesRefreshState,
    publication: PublicationRead | None,
    key: str,
    edit: IssueMetadataEdit,
) -> IssueDefault | None:
    if not edit.pin_inherited:
        return None
    # Derive attribution from the current verified data, never from a client label.
    default = issue_defaults(state, publication).get(key)
    if not default or default.value != edit.value:
        raise IssueMetadataEditError(
            "The inherited value changed. Reopen the editor before locking it."
        )
    return default


def apply_library_field(
    state: SeriesRefreshState,
    key: str,
    edit: IssueMetadataEdit,
    values: dict[str, object],
    origins: dict[str, FieldOrigin],
    *,
    publication: PublicationRead | None = None,
) -> None:
    """Apply a library decision, including library-only fields in a paired save."""
    member = state.issues[0]
    previous = origins.get("black_and_white") if key == "interior_color" else origins.get(key)
    if key == "cover_type" and (
        build := normalize(construction=member.values.cover_type).construction
    ):
        # Move a legacy construction and its original protection together only
        # when this slot is actually reused. Never replace a separate decision.
        if previous and "construction" not in origins and not values.get("construction"):
            values["construction"] = build
            origins["construction"] = previous.model_copy(update={"field": "construction"})
        values[key] = None
        previous = None
    pin = _pinned_default(state, publication, key, edit)
    copied_from = pin.source if pin else issue_edit_source(state, key, edit, previous)
    if edit.source == "custom" and isinstance(edit.value, str):
        values[key] = custom_issue_value(key, edit.value)
        if key == "prices":
            values[key] = with_markets(
                cast("tuple[IssuePriceEntry, ...]", values[key]), member.values.prices or ()
            )
    elif (
        edit.source == "custom" and key in STRUCTURED_ISSUE_FIELDS and isinstance(edit.value, tuple)
    ):
        values[key] = edit.value
    elif edit.source == "clear":
        values[key] = () if key == "credits" else None
    elif edit.source in {"library", "reset"}:
        if key == "description":
            values[key] = plain_description(member.baseline, member.values.description)
        if key == "interior_color":
            values[key] = interior_color(
                member.values.interior_color, member.values.black_and_white
            )
        if key in PUBLICATION_FIELDS and (
            key not in origins or (edit.protect and not values.get(key))
        ):
            fact = PUBLICATION_FIELDS[key]
            if publication and fact not in publication.inherited:
                values[key] = (
                    publication.volume_number
                    if key == "volume_number"
                    else publication_choice(publication, key)
                )
                source = publication.sources.get(fact)
                if source == "locg":
                    copied_from = "locg"
                elif source and source in MetadataSource:
                    copied_from = MetadataSource(source)
            if edit.protect and not values.get(key):
                raise IssueMetadataEditError("Choose a publication value before locking it.")
    else:
        raise IssueMetadataEditError("Only local corrections can be saved to the library.")
    if key == "imprint" and values.get(key):
        if not state.series.values.publisher:
            raise IssueMetadataEditError("Set the series publisher before assigning an imprint.")
        if edit.source == "custom":
            values[key] = state.publisher_names.imprint(
                state.series.values.publisher, str(values[key])
            )
    world_ids, world_source = (
        _world_ids(edit, previous, member.values.universes, values.get(key))
        if key == "universes"
        else ((), None)
    )
    origins[key] = FieldOrigin(
        field=key,
        domain=field_domain(MetadataEntityKind.ISSUE, key),
        observed_at=_edit_observed_at(key, edit, origins.get(key)),
        user_override=bool(edit.protect),
        provider_managed=not edit.protect,
        copied_from=copied_from,
        pinned_from=pin.scope if pin else None,
        rating_count=_selected_votes(key, edit, origins.get(key)),
        retained_world_source=world_source,
        resource_ids=world_ids
        if key == "universes"
        else _selected_ids(
            edit,
            origins.get(key),
            same_cast=bool(
                (edit.cast or edit.subjects) and values[key] == getattr(member.values, key)
            ),
        ),
        retained_cast=_retained_cast(edit, previous, getattr(member.values, key), values.get(key))
        if key in ("characters", "teams", "locations")
        else None,
    )
    if key == "black_and_white":
        values.pop("interior_color", None)
        origins.pop("interior_color", None)


def edited_content_rating(
    metadata: SeriesRefreshState,
    review: IssueMetadataEditorReview,
    origins: dict[str, FieldOrigin],
) -> ContentRating | None:
    """Keep XML approval separate from the label and its refresh lock."""
    saved = metadata.issues[0].values.content_rating
    rating = saved
    edit = review.edits.get("content_rating")
    if edit:
        if edit.source == "clear":
            rating = None
        elif edit.source == "custom" and isinstance(edit.value, str):
            if not saved or saved.label != edit.value:
                rating = cast("ContentRating", custom_issue_value("content_rating", edit.value))
        elif edit.source not in {"library", "reset"}:
            raise IssueMetadataEditError("Choose a library content rating.")
        if edit.classification is not None:
            if rating is None:
                raise IssueMetadataEditError("Enter a content rating before classifying it.")
            classification = None if edit.classification == "auto" else edit.classification
            if classification != rating.classification:
                rating = rating.model_copy(
                    update={"classification": classification, "xml_choice": None}
                )
        origins["content_rating"] = FieldOrigin(
            field="content_rating",
            domain=field_domain(MetadataEntityKind.ISSUE, "content_rating"),
            observed_at=datetime.now(UTC),
            user_override=bool(edit.protect),
            provider_managed=not edit.protect,
            copied_from=issue_edit_source(
                metadata, "content_rating", edit, origins.get("content_rating")
            ),
        )
    if rating and "age_rating" in review.edits:
        rating = rating.model_copy(update={"xml_choice": None})
    return rating


def _protected_archive_fields(ci: Element, mi: Element) -> list[IssueMetadataEditorField]:
    pages = sum(1 for _ in ci.iterfind("Pages/Page"))
    series = mi.find("Series")
    resources = sum(
        1 for node in mi.iterfind(".//*[@id]") if node is not series and node.get("id", "").strip()
    )
    modified = mi.find("LastModified")
    stamp = ""
    if modified is not None:
        # Comments and processing instructions aren't part of the timestamp.
        stamp = ((modified.text or "") + "".join(child.tail or "" for child in modified)).strip()
        if len(stamp) > 96:
            stamp = "Timestamp recorded (too long to display)"
    rows = (
        (
            "Pages",
            "ComicInfo page annotations",
            ("1 page entry" if pages == 1 else f"{pages} page entries") if pages else "",
            "Counts page entries in ComicInfo.xml, not pages in the book or your reading progress.",
        ),
        (
            "LastModified",
            "MetronInfo source timestamp",
            stamp,
            "LastModified in MetronInfo.xml, not the release date or the file's modification time.",
        ),
        (
            "ResourceIDs",
            "MetronInfo resource IDs",
            ("1 entry with an ID" if resources == 1 else f"{resources} entries with IDs")
            if resources
            else "",
            "Counts entries such as creators and tags. Excludes series and issue provider IDs.",
        ),
    )
    return [
        IssueMetadataEditorField(
            key=f"xml.{key}", label=label, current=value, proposed=value, reason=reason
        )
        for key, label, value, reason in rows
    ]


def prepare_issue_editor(
    metadata: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    assembled_series: MetadataSnapshot,
    assembled_issue: MetadataSnapshot,
    files: ArchiveMetadataFiles,
    review: IssueMetadataEditorReview,
    *,
    publication: PublicationRead | None = None,
) -> tuple[
    MetadataSnapshot, MetadataSnapshot, list[IssueMetadataEditorField], IssueMetadataEditorReview
]:
    """Never use client-supplied source values or adopt unselected descriptive changes."""
    series_state, issue_state = metadata.series, metadata.issues[0]
    if review.library_revision and review.library_revision != issue_library_revision(metadata):
        raise IssueMetadataEditError(
            "This issue changed. Reopen the editor before reviewing the file."
        )
    issue_sources = saved_field_sources(issue_state)
    series = assembled_series.model_copy(update={"values": series_state.values})
    issue = assembled_issue.model_copy(update={"values": issue_state.values})
    origins = {origin.field: origin for origin in issue.origins}
    values = issue.values.model_dump()
    rating = edited_content_rating(metadata, review, origins)
    fields: list[IssueMetadataEditorField] = []
    effective = dict(review.edits)
    correction = review.edits.get("content_rating")
    projection = None
    file_choice = isinstance(review, ManagedIssueReview) and bool(review.file_revision)
    if correction and correction.source == "clear" and file_choice:
        effective["age_rating"] = IssueMetadataEdit(source="clear", protect=correction.protect)
    elif (
        correction
        and rating
        and (
            correction.source == "custom"
            or correction.classification is not None
            or (file_choice and correction.source == "library")
        )
    ):
        projection = rating.file_rating
        # Legacy classification-only edits never authorized a one-sided file change.
        if projection and projection.labels[0] is None and not file_choice:
            projection = None
        if projection:
            if (
                file_choice
                and issue_state.legacy_rating_protected
                and projection == issue_state.values.age_rating
                and correction.selection
                and correction.selection.source in {"ComicInfo.xml", "MetronInfo.xml"}
            ):
                # The old lock belonged to the file, not the library field the editor loaded.
                correction = correction.model_copy(update={"protect": True})
                effective["content_rating"] = correction
                origins["content_rating"] = origins["content_rating"].model_copy(
                    update={"user_override": True, "provider_managed": False}
                )
            effective["age_rating"] = IssueMetadataEdit(
                source="custom", value=projection.value, protect=correction.protect
            )
            rating = rating.model_copy(update={"xml_choice": projection})
    values["content_rating"] = rating
    color_edit = review.edits.get("interior_color")
    if color_edit and color_edit.source == "reset" and "interior_color" not in origins:
        # Legacy issues only stored an override for the XML flag.
        del effective["interior_color"]
    for key, library_edit in review.edits.items():
        if key in LIBRARY_ONLY_FIELDS:
            apply_library_field(
                metadata, key, library_edit, values, origins, publication=publication
            )
    if color_edit:
        flag = comicinfo_flag(cast("str | None", values.get("interior_color")))
        effective["black_and_white"] = (
            IssueMetadataEdit(source="custom", value=flag.value, protect=color_edit.protect)
            if color_edit.source == "custom" and flag
            else color_edit
        )
    native_barcodes: dict[str, object] = {}
    ci, mi = preserved_roots(files, allow_price_review=True)
    raw_count = mi.findtext("CommunityRating/RatingCount", "").strip()
    # The XML schema allows unbounded positive integers. Preserve unsupported
    # values in the document rather than truncating or guessing a vote count.
    votes = None
    if len(raw_count) <= 128 and raw_count.removeprefix("+").isdecimal():
        parsed = int(raw_count)
        if 0 < parsed <= 2147483647:
            votes = parsed
    links: DocumentLinks | None = None
    for field, (label, input_type) in EDITABLE_FIELDS.items():
        file_votes = votes if field == "community_rating" else None
        current = getattr(issue_state.values, field)
        if field == "description" and field not in issue_state.overrides:
            current = plain_description(issue_state.baseline, issue_state.values.description)
        options: dict[str, object] = {"library": current}
        locked_reason = ""
        help_text = FIELD_HELP.get(field, "")
        if field == "web_links":
            try:
                links = DocumentLinks.read(ci, mi, issue_state.provider_links)
            except ValueError as exc:
                locked_reason = str(exc)
            else:
                if links.primary_locked:
                    help_text += " The current primary link is a protected provider link."
        if field == "community_rating" and annotated_rating(mi):
            locked_reason = RATING_LOCKED
        for source, document, root in (
            ("ComicInfo.xml", archive.comicinfo, ci),
            ("MetronInfo.xml", archive.metroninfo, mi),
        ):
            value: object
            if field in SINGLE_DOCUMENT and source != SINGLE_DOCUMENT[field]:
                continue
            if field == "web_links":
                if links is None:
                    continue
                value = (links.comicinfo if root is ci else links.metron) or None
            elif field in COMICINFO_ONLY_TAGS:
                try:
                    value = embedded_comicinfo_value(field, ci.findtext(COMICINFO_ONLY_TAGS[field]))
                except ValueError as exc:
                    locked_reason = (
                        f"{label} is read-only. {exc} Leave it unchanged or correct the source."
                    )
                    continue
            elif (
                field in METRON_ONLY_TAGS
                or field in NATIVE_BARCODES
                or field in METRON_TITLE_LISTS
                or field in {"universes", "prices"}
            ):
                try:
                    if field in NATIVE_BARCODES:
                        value = metron_simple_text(mi, "GTIN/" + NATIVE_BARCODES[field])
                        native_barcodes[field] = value
                    elif field in METRON_ONLY_TAGS:
                        value = metron_simple_text(mi, METRON_ONLY_TAGS[field])
                    elif field in METRON_TITLE_LISTS:
                        value = embedded_metron_titles(mi, METRON_TITLE_LISTS[field]) or None
                    elif field == "prices":
                        value = embedded_prices(mi)
                    else:
                        value = embedded_universes(mi)
                except ValueError as exc:
                    locked_reason = (
                        f"{label} is read-only. {exc} Leave it unchanged or correct the source."
                    )
                    continue
            elif field == "notes":
                try:
                    value = document_notes(root).prose
                except UneditableNotesError as exc:
                    locked_reason = str(exc)
                    continue
            elif field == "community_rating":
                value = embedded_score(root)
            elif field in LABEL_XML_PATHS:
                ci_path, mi_path = LABEL_XML_PATHS[field]
                value = embedded_labels(root, ci_path if root is ci else mi_path) or None
            elif field == "age_rating":
                value = root.findtext("AgeRating")
            elif field == "imprint":
                value = root.findtext("Imprint" if root is ci else "Publisher/Imprint")
            elif field == "story_arcs":
                value = editor_arc_value(root, comicinfo=root is ci)
            else:
                value = getattr(document.issue, field)
            if value is not None:
                options[source] = value
        key = cast("EditableIssueField", field)
        edit = effective.get(key)
        if field == "gtin" and edit is None and not locked_reason:
            # Follow an existing mirror only. Never infer one from a blank or unrelated GTIN.
            saved = origins.get("gtin")
            if not (saved and saved.user_override and current != options.get("ComicInfo.xml")):
                edit = _mirrored_edit(options.get("ComicInfo.xml"), native_barcodes, values, review)
                if edit:
                    effective[key] = edit
        previous = origins.get(field)
        reset_only = bool(
            field == "web_links" and locked_reason and previous and previous.user_override
        )
        if reset_only:
            locked_reason += " Remove the manual override to keep the file as it is."
        if edit and locked_reason and not (reset_only and edit.source == "reset"):
            raise IssueMetadataEditError(locked_reason)
        if (
            edit
            and edit.source.endswith(".xml")
            and field in SINGLE_DOCUMENT
            and edit.source != SINGLE_DOCUMENT[field]
        ):
            raise IssueMetadataEditError(f"{label} is stored in {SINGLE_DOCUMENT[field]} only.")
        # Older select-all clients sent "keep library" even when no source had a value.
        if edit and edit.source == "library" and edit.primary_provider is not None and not current:
            # Changing the preferred provider does not clear descriptive links in the file.
            edit = None
        elif (
            edit and edit.source == "library" and all(v in (None, "", ()) for v in options.values())
        ):
            del effective[key]
            edit = None
        if edit is not None:
            if field == "age_rating" and projection:
                values[field] = projection
            elif edit.source in ("isbn", "upc"):
                projected = _native_choice(edit.source, review, native_barcodes, values)
                if not projected:
                    raise IssueMetadataEditError(
                        f"Enter a valid Metron {edit.source.upper()} before using it in ComicInfo."
                    )
                values[field] = projected
            elif edit.source == "custom":
                values[field] = (
                    edit.value
                    if isinstance(edit.value, tuple)
                    else custom_issue_value(field, edit.value or "")
                )
            elif edit.source == "clear":
                values[field] = () if field == "credits" else None
            elif edit.source == "reset":
                if previous is None or not previous.user_override:
                    raise IssueMetadataEditError(f"{label} has no manual override to remove.")
            elif edit.source in options:
                if options[edit.source] in (None, "", ()):
                    raise IssueMetadataEditError(
                        f"{label} has no value in that source. Leave it unchanged "
                        "or choose Clear value to keep it empty."
                    )
                if field == "community_rating" and not _selectable(field, options[edit.source]):
                    raise IssueMetadataEditError(RATING_HELP)
                if (
                    field in SINGLE_DOCUMENT
                    and field not in FLAG_CHOICES
                    and not _selectable(field, options[edit.source])
                ):
                    raise IssueMetadataEditError(
                        f"{label} cannot be adopted as stored. Enter a correction or clear it."
                    )
                if field in FLAG_CHOICES and not _selectable(field, options[edit.source]):
                    raise IssueMetadataEditError(
                        f"Unrecognized {label} value. Choose a listed correction or clear it."
                    )
                if field == "story_arcs" and isinstance(options[edit.source], str):
                    raise IssueMetadataEditError(
                        "These arc names and positions cannot be paired safely. "
                        "Enter corrections or choose Clear value."
                    )
                if field == "imprint" and not selectable_imprint(options[edit.source]):
                    raise IssueMetadataEditError(
                        "Enter an imprint of up to 255 printable characters, or choose Clear value."
                    )
                if field in LABEL_XML_PATHS and not selectable_labels(
                    options[edit.source],
                    characters=field == "characters",
                    places_or_teams=field in ("teams", "locations"),
                ):
                    raise IssueMetadataEditError(
                        f"These {field} cannot be written to both formats. "
                        f"Enter the {field} to keep or choose Clear value."
                    )
                if (
                    field == "age_rating"
                    and options[edit.source] is not None
                    and options[edit.source] not in EXACT_XML_RATINGS
                ):
                    raise IssueMetadataEditError(
                        "This rating has no exact equivalent in both formats. "
                        "Choose a shared rating or clear it."
                    )
                values[field] = options[edit.source]
                if field == "genres" and edit.source in {"ComicInfo.xml", "MetronInfo.xml"}:
                    values[field] = normalize_genres(cast("tuple[str, ...]", values[field]))
            else:
                raise ArchiveMetadataRenderError("choices_changed", field)
            locked = edit.source != "reset" if edit.protect is None else edit.protect
            pin = _pinned_default(metadata, publication, field, edit)
            if field == "black_and_white" and color_edit:
                # ComicInfo's flag is a projection, not an independent source choice.
                palette = origins["interior_color"]
                pinned_from, copied_from = palette.pinned_from, palette.copied_from
            else:
                pinned_from = pin.scope if pin else None
                copied_from = (
                    pin.source if pin else issue_edit_source(metadata, field, edit, previous)
                )
            world_ids, world_source = (
                _world_ids(edit, previous, metadata.issues[0].values.universes, values.get(field))
                if field == "universes"
                else ((), None)
            )
            origins[field] = FieldOrigin(
                field=field,
                domain=field_domain(issue.entity_kind, field),
                observed_at=_edit_observed_at(field, edit, previous),
                user_override=locked,
                provider_managed=not locked,
                pinned_from=pinned_from,
                copied_from=copied_from,
                rating_count=_selected_votes(field, edit, previous, file_votes),
                retained_world_source=world_source,
                resource_ids=world_ids
                if field == "universes"
                else _selected_ids(
                    edit,
                    previous,
                    same_cast=bool(
                        (edit.cast or edit.subjects)
                        and values[field] == getattr(metadata.issues[0].values, field)
                    ),
                ),
                retained_cast=_retained_cast(
                    edit, previous, getattr(metadata.issues[0].values, field), values.get(field)
                )
                if field in ("characters", "teams", "locations")
                else None,
            )
            if (
                field == "black_and_white"
                and not color_edit
                and edit.source not in {"library", "reset"}
            ):
                values.pop("interior_color", None)
                origins.pop("interior_color", None)
            if (
                field == "imprint"
                and edit.source not in {"reset", "library"}
                and series.values.publisher
                and values[field]
            ):
                values[field] = metadata.publisher_names.imprint(
                    series.values.publisher, values[field]
                )
        if field == "gtin":
            generic = barcode_gtin(
                "gtin",
                values[field] if edit and edit.source != "reset" else options.get("ComicInfo.xml"),
            )
            if generic and (barcode_kind := native_kind(generic)):
                sibling = _native_choice(barcode_kind, review, native_barcodes, values)
                typed_edit = review.edits.get(barcode_kind)
                if (
                    sibling
                    and sibling.zfill(14) != generic.zfill(14)
                    and (
                        (edit and edit.source != "reset")
                        or (typed_edit and typed_edit.source != "reset")
                    )
                ):
                    raise IssueMetadataEditError(
                        f"The ComicInfo barcode and Metron {barcode_kind.upper()} disagree. "
                        f"Choose Use Metron {barcode_kind.upper()} for the ComicInfo barcode, "
                        "correct both values, or clear the one that does not belong."
                    )
        if field == "prices" and edit and edit.source not in ("clear", "reset"):
            entries = MetadataValues.model_validate(values).prices or ()
            embedded = options.get("MetronInfo.xml")
            try:
                prices = with_markets(entries, issue_state.values.prices or ())
                prices = with_markets(prices, embedded if isinstance(embedded, tuple) else ())
                if any(not p.country for p in prices):
                    raise ValueError("Missing market")
            except ValueError:
                raise IssueMetadataEditError(
                    "MetronInfo requires a country for every price. "
                    "Add a matching country, such as FR 4.99 EUR, or save to the library only."
                ) from None
            values[field] = prices
        proposed = MetadataValues.model_validate(values)
        if field == "web_links" and links and edit and edit.source != "reset":
            try:
                links.checked_web(proposed.web_links or ())
            except ValueError as exc:
                raise IssueMetadataEditError(str(exc)) from None
        if field == "community_rating":
            help_text = _score_help(
                raw_count,
                reviewed=edit is not None and edit.source != "reset",
                keeps_average=proposed.community_rating == options.get("MetronInfo.xml"),
            )
        differs = any(value != current for value in options.values())
        if field == "title":
            projected_title = archive_issue_title(issue_state.values.title)
            differs = any(
                value != projected_title for source, value in options.items() if source != "library"
            )
        if field == "credits" and current is not None:
            # Keep literal file choices visible without treating an XML projection as an edit.
            billed = archive.comicinfo.issue.credits
            detailed = archive.metroninfo.issue.credits
            differs = not files.legacy_artist_projection and (
                (
                    billed is not None
                    and not comicinfo_credits_match(billed, current, legacy_artist=False)
                )
                or (detailed is not None and detailed != xml_credits(current))
            )
        if field == "age_rating" and isinstance(current, SharedAgeRating):
            differs = (ci.findtext("AgeRating"), mi.findtext("AgeRating")) != current.labels
        arc_draft: tuple[IssueArcEntry, ...] = ()
        universe_draft: tuple[IssueUniverseEntry, ...] = ()
        price_draft: tuple[IssuePriceEntry, ...] = ()
        if field == "prices":
            price_xml = cast(
                "tuple[IssuePriceEntry, ...] | str | None", options.get("MetronInfo.xml")
            )
            if issue_state.values.prices:
                original_prices = issue_state.values.prices
                try:
                    differs = not xml_prices_match(
                        price_xml, project_prices(original_prices, price_xml)
                    )
                except ValueError:
                    differs = True
            if current or (previous and previous.user_override):
                price_draft = issue_state.values.prices or ()
            elif isinstance(price_xml, tuple):
                price_draft = price_xml
        if field == "universes":
            embedded = options.get("MetronInfo.xml")
            if current or (previous and previous.user_override):
                universe_draft = issue_state.values.universes or ()
            elif isinstance(embedded, tuple):
                universe_draft = embedded
        if field == "story_arcs":
            left, right = options.get("ComicInfo.xml"), options.get("MetronInfo.xml")
            expected = issue_state.values.story_arcs or ()
            differs = (left or ()) != comicinfo_arcs(expected) or (right or ()) != expected
            if expected or (previous and previous.user_override):
                arc_draft = expected
            elif isinstance(right, tuple) and (
                left is None or left == right or left == comicinfo_arcs(right)
            ):
                arc_draft = right
            elif isinstance(left, tuple) and right is None:
                arc_draft = left
        suggestions: tuple[FeaturedChoice, ...] = ()
        if review.library_revision and field == "main_character_or_team":
            for index, (document_name, root) in enumerate(
                (("ComicInfo.xml", ci), ("MetronInfo.xml", mi))
            ):
                names = cast_names(
                    embedded_labels(root, LABEL_XML_PATHS["characters"][index]),
                    embedded_labels(root, LABEL_XML_PATHS["teams"][index]),
                )
                suggestions += featured_choices(
                    tuple(
                        (kind, name) for kind, name in names if name != options.get(document_name)
                    ),
                    issue_state.local_id,
                    cast("EmbeddedDocument", document_name),
                )
        fields.append(
            IssueMetadataEditorField(
                key=f"issue.{field}",
                featured_choices=suggestions,
                xml_conflict_key=EDITOR_XML_FIELDS.get(cast("EditorXmlField", field)),
                label=label,
                current=display_editor_value(current),
                current_source_label=issue_sources.get(field),
                proposed=display_editor_value(
                    current if field == "description" and edit is None else getattr(proposed, field)
                ),
                editable=not locked_reason or reset_only,
                reset_only=reset_only,
                input_type=input_type,
                arc_draft=arc_draft,
                universe_draft=universe_draft,
                price_draft=price_draft,
                link_draft=(
                    issue_state.values.web_links or ()
                    if current or (previous and previous.user_override)
                    else tuple(dict.fromkeys((*links.metron, *links.comicinfo)))
                )
                if field == "web_links" and links
                else (),
                primary_link_locked=bool(field == "web_links" and links and links.primary_locked),
                options=[
                    IssueMetadataEditorOption(
                        source=source,
                        value=display_editor_value(value),
                        selectable=_selectable(field, value),
                        rating_count=file_votes if source == "MetronInfo.xml" else None,
                        rows=structured_rows(value) if review.library_revision else None,
                        proof=choice_proof(
                            issue.entity_kind,
                            issue_state.local_id,
                            field,
                            _choice_value(value),
                            cast("EmbeddedDocument", source),
                            rating_count=file_votes if source == "MetronInfo.xml" else None,
                        )
                        if review.library_revision
                        and field in (*ISSUE_EDITOR_FIELDS, "age_rating")
                        and source in ("ComicInfo.xml", "MetronInfo.xml")
                        and value
                        else None,
                    )
                    for source, value in options.items()
                ],
                allowed_values=EXACT_XML_RATINGS
                if field == "age_rating"
                else FLAG_CHOICES.get(field, ()),
                overridden=bool(previous and previous.user_override),
                differs=differs
                or bool(
                    (field in {"notes", "web_links"} or field in SINGLE_DOCUMENT)
                    and locked_reason
                    and previous
                    and previous.user_override
                )
                or (
                    field in EDITOR_XML_FIELDS
                    and field != "prices"
                    and current is not None
                    and bool(previous and previous.user_override)
                    and len(options) < (2 if field in SINGLE_DOCUMENT else 3)
                ),
                selected=key in effective,
                origin=issue_sources.get(field, "None"),
                reason=locked_reason
                or (
                    "Set the publisher in the series editor before adding or keeping an imprint. "
                    "To remove an existing imprint from this issue, choose Clear value."
                    if field == "imprint" and not series.values.publisher
                    else help_text
                ),
            )
        )
    issue = MetadataSnapshot.model_validate(
        {
            **issue.model_dump(),
            "values": values,
            "origins": tuple(origins.values()),
            "diagnostics": tuple(
                item
                for item in issue.diagnostics
                if not any(item.startswith(f"archive:issue:{field}:") for field in effective)
            ),
        }
    )
    for kind, state, applicable, labels in (
        (
            "series",
            series_state,
            SERIES_FIELDS | {"archive_format"},
            saved_field_sources(series_state),
        ),
        ("issue", issue_state, ISSUE_FIELDS, issue_sources),
    ):
        for field in MetadataValues.model_fields:
            if field not in applicable or (kind == "issue" and field in EDITABLE_FIELDS):
                continue
            value = display_editor_value(getattr(state.values, field))
            fields.append(
                IssueMetadataEditorField(
                    key=f"{kind}.{field}",
                    label=f"{kind.title()} {field.replace('_', ' ')}",
                    current=value,
                    current_source_label=labels.get(field),
                    proposed=value,
                    reason=(
                        "Series-wide field: use the series workflow; "
                        "this editor changes one issue only."
                    )
                    if kind == "series"
                    else (
                        "Protected identity or artwork field. "
                        "Use provider links or the appropriate artwork workflow."
                    ),
                )
            )
        for identity in state.identities:
            fields.append(
                IssueMetadataEditorField(
                    key=f"{kind}.id.{identity.namespace}",
                    label=f"{kind.title()} {identity.namespace} ID",
                    current=identity.external_id,
                    proposed=identity.external_id,
                    reason="Identity is protected. Review provider links to change a match.",
                )
            )
    fields.extend(_protected_archive_fields(ci, mi))
    return series, issue, fields, review.model_copy(update={"edits": effective})
