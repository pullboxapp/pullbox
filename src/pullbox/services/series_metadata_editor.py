"""Canonical series corrections with retained, independently guarded sidecar work."""

import asyncio
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict
from typing import cast as type_cast

from pydantic import TypeAdapter
from sqlalchemy import JSON, Text, cast, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from pullbox.core.countries import COUNTRY_ALIASES, COUNTRY_OPTIONS
from pullbox.core.genres import normalize_genres
from pullbox.core.languages import LANGUAGE_OPTIONS
from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.metadata_plain_text import plain_description
from pullbox.core.naming_type_detection import detect_issue_type_from_metadata_title
from pullbox.core.publication import (
    ISSUE_PUBLICATION_OPTIONS,
    PHYSICAL_LABELS,
    PUBLICATION_FIELDS,
    PUBLICATION_OPTIONS,
    publication_choice,
    publication_choices,
    publication_label,
)
from pullbox.core.series_codes import SERIES_CODES
from pullbox.core.series_sidecar import read_series_sidecar, render_series_sidecar
from pullbox.core.source_sidecars import parse_source_sidecar
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueType
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.series import SeriesStatus, SeriesType
from pullbox.schemas.metadata_labels import normalize_keywords
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    field_domain,
)
from pullbox.schemas.series_metadata_editor import (
    EditableSeriesField,
    SeriesMetadataEditorField,
    SeriesMetadataEditorOption,
    SeriesMetadataEditorPreview,
    SeriesMetadataEditorReview,
    SeriesMetadataEditorSource,
)
from pullbox.schemas.series_publication_titles import SeriesPublicationTitle
from pullbox.services.archive_metadata_binding import ArchiveMetadataBindingError
from pullbox.services.library_mutation_coordination import (
    finish_short_mutation,
    lock_file_mutation_admission,
)
from pullbox.services.metadata_assembly import assemble_metadata, missing_metadata_value
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_editor_origins import (
    choice_proof,
    publication_source,
    retained_source,
    saved_field_sources,
    verified_selection,
)
from pullbox.services.metadata_entity_values import apply_series_metadata_values
from pullbox.services.metadata_imprints import series_labels
from pullbox.services.metadata_issue_labels import SERIES_LABEL_FIELDS
from pullbox.services.metadata_series_refresh_state import (
    SeriesRefreshState,
    read_series_refresh_state,
)
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.provider_artwork import allowed_artwork_url
from pullbox.services.publication_classification import classification
from pullbox.services.series_sidecar import (
    SidecarBinding,
    SidecarTarget,
    inspect_series_sidecar_binding,
    read_series_sidecar_binding,
    write_editor_sidecar_target,
)
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem

_YEAR_FLAGS = {"year_start_uncertain": "year_start", "year_end_uncertain": "year_end"}

# Keep old API and sidecar fields readable without offering a second editor.
_NON_EDITABLE = frozenset(
    {
        "binding",
        "archive_format",
        "series_type",
        "color",
        "publication_frequency",
        *_YEAR_FLAGS,
        *(ISSUE_PUBLICATION_OPTIONS.keys() - {"distribution"}),
        *PHYSICAL_LABELS,
    }
)

FIELDS = {
    "title": ("Title", "text"),
    "sort_title": ("Sort title", "text"),
    "publication_titles": ("Alternate publication titles", "titles"),
    "publisher": ("Publisher", "text"),
    "imprint": ("Imprint", "text"),
    "description": ("Description", "textarea"),
    "genres": ("Genres", "textarea"),
    "keywords": ("Keywords", "textarea"),
    "year_start": ("Start year", "number"),
    "year_start_uncertain": ("Start year certainty", "select"),
    "year_end": ("End year", "number"),
    "year_end_uncertain": ("End year certainty", "select"),
    "status": ("Status", "select"),
    "series_type": ("Type", "select"),
    "publication_type": ("Publication type", "publication"),
    "publishing_format": ("Publishing format", "publication"),
    "distribution": ("Distribution", "publication"),
    "publication_edition": ("Edition", "publication"),
    "publication_binding": ("Binding", "publication"),
    "construction": ("Construction", "publication"),
    "archive_format": ("Publication format", "select"),
    "volume": ("Series volume", "text"),
    "volume_count": ("Total volumes", "number"),
    "language": ("Language", "select"),
    "country": ("Country", "select"),
    "publication_frequency": ("Publication frequency", "text"),
    "color": ("Color", "text"),
    "dimensions": ("Dimensions", "text"),
    "paper_stock": ("Paper stock", "text"),
    "binding": ("Binding", "text"),
    "publication_notes": ("Publication notes", "textarea"),
}
_FIELD_HELP = {
    "volume": "Identifies the series run, not a numbered book in the series.",
    "volume_count": "Total volumes in this series, not the number of issues.",
    "distribution": "Applies unless an issue has its own distribution.",
    "publication_titles": (
        "These titles do not change the alternate names used for search and import."
    ),
    "genres": "Choose a genre or add a custom name without commas.",
    "keywords": "One keyword per line. Commas stay part of the keyword.",
}
_CERTAINTY = {"Exact": False, "Approximate": True}
REQUIRED = frozenset({"title", "sort_title", "status", "series_type"})
_PUBLIC_SIDECAR_KEYS = {
    "title": ("name", "title", "series"),
    "year_start": ("year", "year_start"),
    "volume_count": ("volume_count", "volumecount"),
    "description": ("description", "summary"),
    "series_type": ("booktype", "series_type", "type"),
    "status": ("status", "series_status"),
    "publication_titles": (),  # Only the verified snapshot defines localized titles.
}
_MAX_PLAN_BYTES = 4 * 1024 * 1024


class _FolderResult(TypedDict):
    directory: str
    state: str
    reason: str | None


_SETTLED = frozenset({ItemState.COMPLETED, ItemState.SKIPPED})


@dataclass(frozen=True)
class SeriesEditorPlan:
    state: SeriesRefreshState
    snapshot: MetadataSnapshot
    binding: SidecarBinding | None
    targets: tuple[SidecarTarget, ...]
    edited_fields: frozenset[str]
    mode: str
    warnings: tuple[str, ...] = ()
    # Report only. The executor builds its items exclusively from targets.
    previous_results: tuple[_FolderResult, ...] = ()


@dataclass(frozen=True)
class PreparedSeriesEditor:
    state: SeriesRefreshState
    snapshot: MetadataSnapshot
    binding: SidecarBinding | None
    targets: tuple[SidecarTarget, ...]
    preview: SeriesMetadataEditorPreview
    edited_fields: frozenset[str]
    volume_issue_ids: tuple[int, ...]


PLAN = TypeAdapter(SeriesEditorPlan)


def _display(value: object) -> str:
    if isinstance(value, tuple) and all(isinstance(v, str) for v in value):
        return "\n".join(value)
    if isinstance(value, bool):
        return "Approximate" if value else "Exact"
    if isinstance(value, tuple) and all(isinstance(v, SeriesPublicationTitle) for v in value):
        return "\n".join(f"{v.name} ({v.language})" for v in value)
    return "" if value is None else str(value)


def _library_snapshot(state: SeriesRefreshState, now: datetime) -> MetadataSnapshot:
    """Protected artwork is retained, not validated as permission for file output."""
    previous = state.series.baseline
    snapshot = assemble_metadata(
        MetadataEntityKind.SERIES,
        state.series.identities,
        (),
        state.policies,
        now=now,
        current=state.series.values.model_copy(update={"image_url": None}),
        previous=previous.model_copy(
            update={
                "values": previous.values.model_copy(update={"image_url": None}),
            }
        )
        if previous
        else None,
        overrides=state.series.overrides,
    )
    artwork = (
        next((origin for origin in previous.origins if origin.field == "image_url"), None)
        if previous
        else None
    )
    if previous is not None and previous.values.image_url != state.series.values.image_url:
        artwork = FieldOrigin(
            field="image_url",
            domain=field_domain(MetadataEntityKind.SERIES, "image_url"),
            observed_at=now,
            user_override=True,
        )
    return snapshot.model_copy(
        update={
            "values": snapshot.values.model_copy(
                update={"image_url": state.series.values.image_url}
            ),
            "origins": tuple(origin for origin in snapshot.origins if origin.field != "image_url")
            + ((artwork,) if artwork else ()),
        }
    )


def _validated(field: str, value: object) -> object:
    label = FIELDS[field][0]
    if field == "keywords" and value is not None:
        try:
            return normalize_keywords(value)
        except ValueError:
            raise ValueError(
                "Enter up to 128 distinct keywords with up to 255 printable characters each. "
                f"{_FIELD_HELP[field]}"
            ) from None
    if isinstance(value, str):
        if not value.strip() or any(ord(c) < 32 and c not in "\n\r\t" for c in value):
            raise ValueError(f"Enter a valid {label.lower()}.")
        if field not in {"description", "publication_notes"}:
            value = value.strip()
    if value is None and field in REQUIRED:
        raise ValueError(f"{label} cannot be cleared.")
    if field in SERIES_CODES and value is not None:
        if isinstance(value, str) and (code := SERIES_CODES[field](value)):
            return code
        raise ValueError(f"Choose a single supported {field} or clear the field.")
    try:
        if field in _YEAR_FLAGS and isinstance(value, str) and value in _CERTAINTY:
            value = _CERTAINTY[value]
        if field == "status" and value is not None:
            if not isinstance(value, str):
                raise ValueError("Expected status text")
            value = SeriesStatus(value).value
        if field == "series_type" and value is not None:
            if not isinstance(value, str):
                raise ValueError("Expected series type text")
            value = SeriesType(value).value
        if field in SERIES_LABEL_FIELDS and isinstance(value, str):
            value = tuple(line.strip() for line in value.split("\n") if line.strip())
        parsed = getattr(MetadataValues.model_validate({field: value}), field)
        return normalize_genres(parsed) if field == "genres" and parsed else parsed
    except (ValueError, TypeError):
        if field in SERIES_LABEL_FIELDS:
            raise ValueError(
                f"Enter up to 128 distinct {field} with up to 255 characters each. "
                f"{_FIELD_HELP[field]}"
            ) from None
        raise ValueError(f"Enter a valid {label.lower()}.") from None


def _saved_sources(
    binding: SidecarBinding | None, targets: tuple[SidecarTarget, ...]
) -> dict[str, tuple[str, dict[str, object]]]:
    sources: dict[str, tuple[str, dict[str, object]]] = {}
    if binding is None:
        return sources
    for target in targets:
        if target.read.action == "blocked" or target.previous is None:
            continue
        data = read_series_sidecar(target.previous)
        legacy = parse_source_sidecar(target.previous.decode())
        saved: dict[str, object] = {}
        prior = data.get("pullbox")
        if isinstance(prior, dict):
            snapshot = MetadataSnapshot.model_validate(prior["snapshot"])
            if snapshot.identities and set(snapshot.identities) <= set(binding.snapshot.identities):
                saved = snapshot.values.model_dump(exclude={"title"})
        verified_legacy = legacy.get("comicid") is not None and any(
            ref.namespace.value == "comicvine" and ref.external_id == str(legacy["comicid"])
            for ref in binding.snapshot.identities
        )
        if not (saved or verified_legacy):
            continue
        valid = {}
        for field in FIELDS:
            # A present but empty/invalid public value must not resurrect the snapshot.
            value = next(
                (legacy[k] for k in _PUBLIC_SIDECAR_KEYS.get(field, (field,)) if k in legacy),
                saved.get(field),
            )
            if value is None:
                continue
            if field == "series_type" and value == "Print":
                value = "standard"
            try:
                valid[field] = _validated(field, value)
            except ValueError:
                continue
        for key, choice in publication_choices(
            binding=type_cast("str | None", valid.get("binding")),
            publishing=type_cast("str | None", valid.get("archive_format")),
        ).items():
            valid.setdefault(key, choice)
        token = hashlib.sha256(str(target.location.directory).encode()).hexdigest()
        sources[token] = (f"series.json ({Path(target.location.directory).name})", valid)
    return sources


def _render_targets(
    binding: SidecarBinding, targets: tuple[SidecarTarget, ...], edited_fields: frozenset[str]
) -> tuple[SidecarTarget, ...]:
    """Render from the reviewed bytes, never silently recapture a changed source."""
    result = []
    for target in targets:
        if target.read.action == "blocked":
            result.append(target)
            continue
        try:
            content = render_series_sidecar(
                binding.snapshot,
                binding.aliases,
                target.previous,
                updated_at=binding.updated_at,
                edited_fields=edited_fields,
            )
            # An explicit edit publishes the reviewed provenance, including observation times.
            unchanged = target.previous is not None and json.loads(target.previous) == json.loads(
                content
            )
            read = target.read.model_copy(
                update={
                    "action": "unchanged"
                    if unchanged
                    else "create"
                    if target.previous is None
                    else "update",
                    "changes": [] if unchanged else ["Selected series fields and saved provenance"],
                }
            )
        except ValueError:
            content = b""
            read = target.read.model_copy(
                update={
                    "action": "blocked",
                    "reason": (
                        "Selected metadata cannot be safely written to this sidecar. "
                        "Review values or turn off Synchronize series.json in Metadata settings."
                    ),
                }
            )
        result.append(replace(target, content=content, read=read))
    return tuple(result)


async def _volume_candidates(
    session: AsyncSession, series_id: int, *, lock: bool = False
) -> list[Issue]:
    # Catalog rows and legacy defaults may inherit the series type. Unknown or
    # explicit import sources do not grant permission to change a classification.
    catalog_sources = ("comicvine", "comicvine_partial", "pullbox_catalog", *MetadataSource)
    query = (
        select(Issue)
        .where(
            Issue.series_id == series_id,
            Issue.issue_type == IssueType.ISSUE,
            Issue.metadata_source.is_(None) | Issue.metadata_source.in_(catalog_sources),
        )
        .options(load_only(Issue.id, Issue.title, Issue.issue_type))
        .order_by(Issue.id)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update()
    return [
        issue
        for issue in await session.scalars(query)
        if detect_issue_type_from_metadata_title(issue.title) in {IssueType.ISSUE, IssueType.VOLUME}
    ]


async def prepare_series_editor(
    session: AsyncSession,
    series_id: int,
    review: SeriesMetadataEditorReview,
    *,
    include_file_sources: bool = False,
) -> PreparedSeriesEditor:
    if session.new or session.dirty or session.deleted:
        raise ValueError("Finish pending changes before editing series metadata.")
    state = await read_series_refresh_state(session, series_id, include_issues=False)
    series = await session.get(Series, series_id)
    assert series is not None
    snapshot = _library_snapshot(state, series.updated_at)
    binding = None
    targets: tuple[SidecarTarget, ...] = ()
    warnings: list[str] = []
    unsupported_artwork = bool(
        state.series.values.image_url and not allowed_artwork_url(state.series.values.image_url)
    )
    if review.mode != "library_only" and unsupported_artwork:
        warnings.append(
            "Sidecars are unavailable until the protected artwork URL is reviewed. "
            "Library metadata can still be saved."
        )
    elif review.mode != "library_only":
        try:
            binding = await read_series_sidecar_binding(session, series_id)
            targets = await inspect_series_sidecar_binding(binding)
        except ArchiveMetadataBindingError:
            warnings.append(
                "Sidecars are unavailable until the series provider links are verified. "
                "Library metadata can still be saved."
            )
    sources = _saved_sources(binding, targets)
    display_sources = sources
    if include_file_sources and review.mode == "library_only" and not unsupported_artwork:
        try:
            read_binding = await read_series_sidecar_binding(session, series_id)
            display_sources = _saved_sources(
                read_binding, await inspect_series_sidecar_binding(read_binding)
            )
        except ArchiveMetadataBindingError:
            pass
    facts = await classification(session, series, editor=True)
    edited_fields: frozenset[str] = frozenset(
        key
        for key, edit in review.edits.items()
        if not (
            edit.action == "library"
            and (key not in PUBLICATION_FIELDS or not publication_choice(facts, key))
            and getattr(state.series.values, key) in (None, "")
            and all(source.get(key) in (None, "") for _, source in sources.values())
        )
    )
    original = targets
    values = {key: getattr(snapshot.values, key) for key in MetadataValues.model_fields}
    origins = {origin.field: origin for origin in snapshot.origins}
    field_sources = saved_field_sources(state.series)
    series_links = tuple(
        (ref.namespace, ref.external_id, revision)
        for ref, verification, revision in state.series.claims
        if verification is IdentityVerificationState.VERIFIED
    )
    fields = []
    for field, (label, input_type) in FIELDS.items():
        # A certainty belongs to the specific year it described. Changing a lock
        # or an unrelated field must not discard it, or transfer it to another year.
        if field in _YEAR_FLAGS and field not in edited_fields:
            year = _YEAR_FLAGS[field]
            if (
                year in edited_fields
                and values[year] != getattr(state.series.values, year)
                and values[field] is not None
            ):
                values[field] = None
                origins.pop(field, None)
                edited_fields = edited_fields | {field}
        current = getattr(state.series.values, field)
        if field in SERIES_CODES:
            current = SERIES_CODES[field](current) or current
        if field == "description" and field not in state.series.overrides:
            current = plain_description(state.series.baseline, state.series.values.description)
        previous = origins.get(field)
        source_label = field_sources.get(field)
        reason = _FIELD_HELP.get(field, "")
        if field in PUBLICATION_FIELDS:
            current = publication_choice(facts, field)
            legacy = {
                "publication_binding": "binding",
                "construction": "binding",
                "publishing_format": "archive_format",
            }.get(field)
            if (
                previous is None
                and legacy
                and not (
                    legacy == "archive_format"
                    and snapshot.values.archive_format == "Digital Chapter"
                )
            ):
                previous = origins.get(legacy)
                source_label = field_sources.get(legacy)
            if field == "distribution" and len(facts.distribution) > 1:
                reason = (
                    "Current distribution: "
                    + ", ".join(publication_label(item) for item in facts.distribution)
                    + ". Choosing one overrides this list."
                )
            if field == "publication_edition" and len(facts.edition_types) > 1:
                reason = (
                    "Current editions: "
                    + ", ".join(publication_label(item) for item in facts.edition_types)
                    + ". Choosing one overrides this list."
                )
            if not source_label and current:
                source_label = publication_source(facts, field)
        if missing_metadata_value(current):
            source_label = None
        elif (
            not source_label and previous and (previous.user_override or previous.provider_managed)
        ):
            # Unlocked editor values remain custom until a provider replaces them.
            source_label = "Custom"
        edit = review.edits.get(type_cast("EditableSeriesField", field))
        if edit is not None and field in edited_fields:
            if edit.action == "reset":
                if previous is None or not previous.user_override:
                    raise ValueError(f"{label} has no manual override to remove.")
                if field in PUBLICATION_FIELDS:
                    values[field] = current
            elif edit.action == "set":
                values[field] = _validated(field, edit.value)
            elif edit.action == "clear":
                values[field] = _validated(field, None)
            else:
                if edit.action == "sidecar" and (
                    edit.source not in sources or field not in sources[edit.source][1]
                ):
                    raise ValueError(
                        f"The saved source for {label.lower()} is unavailable. "
                        "Review the latest values and choose a source again."
                    )
                selected = (
                    current
                    if edit.action == "library"
                    else sources.get(edit.source or "", ("", {}))[1].get(field)
                )
                if selected is None or selected == "":
                    raise ValueError(
                        f"{label} has no value in that saved source. Leave it unchanged "
                        "or clear it explicitly if the field is optional."
                    )
                # Protecting a saved value isn't an edit to a legacy spelling.
                values[field] = (
                    selected
                    if field in {"keywords", "country"} and edit.action == "library"
                    else _validated(field, selected)
                )
            protected_value = edit.action != "reset" and edit.protect_from_refresh is not False
            copied_from = None
            if edit.selection:
                edition = state.series.edition
                copied_from = verified_selection(
                    edit.selection,
                    snapshot.entity_kind,
                    series_id,
                    field,
                    _display(values[field]),
                    state.series.identities,
                    series_links=(*series_links, edition.proof)
                    if edition and edit.selection.source == "locg"
                    else series_links,
                )
            elif edit.action in {"library", "reset"}:
                copied_from = retained_source(previous)
            elif edit.action == "sidecar":
                copied_from = "series.json"
            origins[field] = FieldOrigin(
                field=field,
                domain=field_domain(snapshot.entity_kind, field),
                observed_at=series.updated_at,
                user_override=protected_value,
                provider_managed=not protected_value,
                copied_from=copied_from,
            )
        choices = (
            [item.value for item in SeriesStatus]
            if field == "status"
            else [item.value for item in SeriesType]
            if field == "series_type"
            else ["Limited Series", "Digital Chapter"]
            if field == "archive_format"
            else list(_CERTAINTY)
            if field in _YEAR_FLAGS
            else []
        )
        proposed_value = values.get(field)
        if field in PUBLICATION_FIELDS and field not in edited_fields:
            proposed_value = current
        if field in SERIES_CODES and isinstance(proposed_value, str):
            proposed_value = SERIES_CODES[field](proposed_value) or proposed_value
        if field == "description" and field not in edited_fields:
            proposed_value = plain_description(snapshot, snapshot.values.description)
        if field == "imprint" and state.series_imprint:
            current = state.series_imprint
            if field not in edited_fields:
                proposed_value = current
        fields.append(
            SeriesMetadataEditorField(
                key=f"series.{field}",
                editable=field not in _NON_EDITABLE,
                label=label,
                current=_display(current),
                current_source_label=source_label,
                proposed=_display(proposed_value),
                input_type=input_type,
                title_draft=(state.series.values.publication_titles or ())
                if field == "publication_titles"
                else (),
                reason=reason,
                overridden=bool(previous and previous.user_override),
                selected=edit is not None,
                changed=field in edited_fields,
                can_clear=field not in REQUIRED,
                options=[
                    SeriesMetadataEditorOption(value=code, label=name)
                    for code, name in LANGUAGE_OPTIONS
                ]
                if field == "language"
                else [
                    SeriesMetadataEditorOption(
                        value=code, label=name, aliases=COUNTRY_ALIASES[code]
                    )
                    for code, name in COUNTRY_OPTIONS
                ]
                if field == "country"
                else [
                    SeriesMetadataEditorOption(value=code, label=name)
                    for code, name in PUBLICATION_OPTIONS[field].items()
                ]
                if field in PUBLICATION_OPTIONS
                else [
                    SeriesMetadataEditorOption(value=value, label=value.replace("_", " ").title())
                    for value in choices
                ],
                sources=[
                    SeriesMetadataEditorSource(
                        token="library", label="Library", value=_display(current)
                    ),
                    *[
                        SeriesMetadataEditorSource(
                            token=token,
                            label=name,
                            value=_display(source[field]),
                            proof=choice_proof(
                                snapshot.entity_kind,
                                series_id,
                                field,
                                _display(source[field]),
                                "series.json",
                            ),
                            titles=type_cast("tuple[SeriesPublicationTitle, ...]", source[field])
                            if field == "publication_titles"
                            else (),
                        )
                        for token, (name, source) in display_sources.items()
                        if field in source
                    ],
                ],
            )
        )
    if "publishing_format" in edited_fields and values["archive_format"] != "Digital Chapter":
        # Limited Series is the only run format with a legacy XML equivalent.
        values["archive_format"] = (
            "Limited Series" if values["publishing_format"] == "limited_series" else None
        )
        if values["archive_format"] or snapshot.values.archive_format:
            origins["archive_format"] = origins["publishing_format"].model_copy(
                update={"field": "archive_format"}
            )
            edited_fields |= {"archive_format"}
    if values["publisher"] and edited_fields & {"publisher", "imprint"}:
        # Selection proofs bind the original provider spelling, not our display label.
        publisher_edit = review.edits.get("publisher")
        imprint_edit = review.edits.get("imprint")
        change_parent = publisher_edit is not None and publisher_edit.action not in {
            "library",
            "reset",
        }
        change_imprint = imprint_edit is not None and imprint_edit.action not in {
            "library",
            "reset",
        }
        split = (
            change_parent
            and not imprint_edit
            and "imprint" not in state.series.overrides
            and not ("imprint" in origins and origins["imprint"].user_override)
            and not values["imprint"]
        )
        owner, imprint = await series_labels(
            session,
            values["publisher"],
            values["imprint"],
            current_id=series.publisher_id,
            allow_split=split,
        )
        if change_parent:
            values["publisher"] = owner.name
        if split and imprint:
            edited_fields = edited_fields | {"imprint"}
            origins["imprint"] = origins["publisher"].model_copy(
                update={"field": "imprint", "domain": field_domain(snapshot.entity_kind, "imprint")}
            )
        if change_imprint or (split and imprint):
            values["imprint"] = imprint
        for item in fields:
            key = item.key.removeprefix("series.")
            if key in {"publisher", "imprint"} and key in edited_fields:
                item.proposed = _display(values[key])
                item.changed = True
    proposed = MetadataValues.model_validate(values)
    if proposed.imprint and not proposed.publisher:
        raise ValueError("Set the series publisher or clear Imprint before saving.")
    for flag, year in _YEAR_FLAGS.items():
        if getattr(proposed, flag) is not None and getattr(proposed, year) is None:
            raise ValueError(f"Set {FIELDS[year][0]} or clear {FIELDS[flag][0]} before saving.")
    volume_issue_ids: tuple[int, ...] = ()
    if review.apply_volume_to_issues:
        type_edit = review.edits.get("series_type")
        if (
            type_edit is None
            or type_edit.action == "reset"
            or proposed.series_type != SeriesType.VOLUME
        ):
            raise ValueError("Select Volume as the series type before applying it to issues.")
        volume_issue_ids = tuple(issue.id for issue in await _volume_candidates(session, series_id))
    if (
        proposed.year_start is not None
        and proposed.year_end is not None
        and proposed.year_end < proposed.year_start
    ):
        raise ValueError("End year cannot be earlier than start year.")
    snapshot = MetadataSnapshot.model_validate(
        {**snapshot.model_dump(), "values": proposed, "origins": tuple(origins.values())}
    )
    if binding is not None:
        targets = _render_targets(replace(binding, snapshot=snapshot), targets, edited_fields)
    protected = [
        ("issue_count", "Issue count", state.series.values.issue_count),
        ("image_url", "Cover artwork", state.series.values.image_url),
        *[
            (
                f"id.{identity.namespace.value}",
                f"{identity.namespace.value} ID",
                identity.external_id,
            )
            for identity in state.series.identities
        ],
    ]
    fields.extend(
        SeriesMetadataEditorField(
            key=f"series.{field}",
            label=label,
            current=_display(value),
            current_source_label=field_sources.get(field),
            proposed=_display(value),
            editable=False,
            can_clear=False,
            reason="Protected catalog or identity field; use its dedicated workflow.",
        )
        for field, label, value in protected
    )
    library_evidence = TypeAdapter(SeriesRefreshState).dump_json(state)
    destination_evidence = TypeAdapter(SidecarBinding | None).dump_json(binding) + TypeAdapter(
        tuple[SidecarTarget, ...]
    ).dump_json(original)
    evidence = library_evidence + review.model_dump_json().encode() + destination_evidence
    if review.apply_volume_to_issues:
        evidence += TypeAdapter(tuple[int, ...]).dump_json(volume_issue_ids)
    if len(evidence) > _MAX_PLAN_BYTES:
        raise ValueError(
            "This sidecar review is too large. Review fewer folders or turn off "
            "Synchronize series.json in Metadata settings."
        )
    preview = SeriesMetadataEditorPreview(
        series_id=series_id,
        mode=review.mode,
        editor_fields=fields,
        editor_changed=bool(edited_fields),
        volume_issue_count=len(volume_issue_ids) if review.apply_volume_to_issues else None,
        targets=[target.read for target in targets],
        ready=bool(edited_fields),
        library_key=hashlib.sha256(library_evidence).hexdigest(),
        destination_key=(
            hashlib.sha256(destination_evidence).hexdigest()
            if review.mode != "library_only"
            else None
        ),
        review_key=hashlib.sha256(evidence).hexdigest(),
        warnings=warnings,
    )
    return PreparedSeriesEditor(
        state, snapshot, binding, targets, preview, edited_fields, volume_issue_ids
    )


async def save_series_editor(
    session: AsyncSession, series_id: int, review: SeriesMetadataEditorReview, review_key: str
) -> SeriesEditorPlan:
    prepared = await prepare_series_editor(session, series_id, review)
    if not prepared.preview.ready or prepared.preview.review_key != review_key:
        raise ValueError(
            "The selected values, library metadata or sidecars changed. "
            "Review the latest values before saving."
        )
    # Release the read snapshot before entering SQLite's writer admission path.
    await session.rollback()
    await lock_file_mutation_admission(session)
    await session.execute(
        select(MetadataSourceConfig.id)
        .order_by(MetadataSourceConfig.source)
        .with_for_update(read=True)
    )
    await session.execute(select(Series.id).where(Series.id == series_id).with_for_update())
    if await read_series_refresh_state(session, series_id, include_issues=False) != prepared.state:
        raise ValueError("Library metadata changed. Review the latest values before saving.")
    if (
        prepared.binding is not None
        and await read_series_sidecar_binding(session, series_id) != prepared.binding
    ):
        raise ValueError(
            "Series folder ownership changed. Review the latest destinations before saving."
        )
    now = datetime.now(UTC)
    snapshot = prepared.snapshot.model_copy(
        update={
            "origins": tuple(
                origin.model_copy(update={"observed_at": now})
                if origin.field in prepared.edited_fields
                else origin
                for origin in prepared.snapshot.origins
            )
        }
    )
    async with metadata_write_scope(session):
        series = await session.get(Series, series_id)
        assert series is not None
        if review.apply_volume_to_issues:
            issues = await _volume_candidates(session, series_id, lock=True)
            if tuple(issue.id for issue in issues) != prepared.volume_issue_ids:
                raise ValueError(
                    "The eligible issues changed. Check the new count before confirming."
                )
            for issue in issues:
                issue.issue_type = IssueType.VOLUME
        if {"status", "year_end"} & prepared.edited_fields:
            # The legacy pin owns both fields. Assembly retained the unselected pin as provenance.
            series.status_override = None
        await apply_series_metadata_values(
            session, series, snapshot.values, before=prepared.state.series.values
        )
        series.updated_at = now
        await save_metadata_baselines(
            session,
            [MetadataBaselineWrite(series_id, snapshot, prepared.state.series.baseline_revision)],
            workflow="editor",
        )
        await session.flush()
        state = await read_series_refresh_state(session, series_id, include_issues=False)
        binding = None
        targets = prepared.targets
        if prepared.binding is not None:
            binding = replace(
                await read_series_sidecar_binding(session, series_id), snapshot=snapshot
            )
            targets = _render_targets(binding, targets, prepared.edited_fields)
        plan = SeriesEditorPlan(
            state,
            snapshot,
            binding,
            targets,
            prepared.edited_fields,
            review.mode,
            tuple(prepared.preview.warnings),
        )
        if len(PLAN.dump_json(plan)) > _MAX_PLAN_BYTES:
            raise ValueError(
                "The retained sidecar plan is too large. Turn off Synchronize series.json "
                "in Metadata settings before trying again."
            )
        return plan


def read_editor_plan(config: dict[str, object]) -> SeriesEditorPlan:
    if set(config) != {"series_id", "series_editor"} or type(config["series_id"]) is not int:
        raise ValueError("Invalid series metadata job.")
    plan = PLAN.validate_python(config["series_editor"])
    directories = [t.location.directory for t in plan.targets] + [
        row["directory"] for row in plan.previous_results
    ]
    if (
        plan.state.series.local_id != config["series_id"]
        or plan.state.issues
        or plan.snapshot != plan.state.series.baseline
        or not plan.edited_fields <= FIELDS.keys()
        or plan.mode not in {"library_only", "library_and_sidecars"}
        or len(directories) > 50
        or len(set(directories)) != len(directories)
        or any(row["state"] not in _SETTLED for row in plan.previous_results)
        or (plan.mode == "library_only" and (plan.binding is not None or directories))
        or (directories and plan.binding is None)
        or (
            plan.binding is not None
            and (
                plan.binding.snapshot != plan.snapshot
                or plan.binding.series_id != plan.state.series.local_id
                or not {row["directory"] for row in plan.previous_results}.issubset(
                    location.directory for location in plan.binding.locations
                )
            )
        )
        or len(PLAN.dump_json(plan)) > _MAX_PLAN_BYTES
    ):
        raise ValueError("Invalid retained series metadata plan.")
    return plan


async def run_series_editor_target(
    session: AsyncSession, plan: SeriesEditorPlan, index: int
) -> dict[str, object]:
    if plan.binding is None or index < 0 or index >= len(plan.targets):
        raise ValueError("Invalid retained sidecar target.")
    if (
        await read_series_refresh_state(session, plan.state.series.local_id, include_issues=False)
        != plan.state
    ):
        raise ValueError("Library metadata is saved but has changed since this job. Preview again.")
    await session.rollback()
    result = await finish_short_mutation(
        asyncio.create_task(
            write_editor_sidecar_target(
                session,
                plan.binding,
                plan.targets[index],
                plan.edited_fields,
            )
        )
    )
    return {
        "directory": result.directory,
        "outcome": "saved" if result.action == "unchanged" else "failed",
        "reason": result.reason,
    }


async def latest_editor_job(session: AsyncSession, series_id: int) -> UtilityJob | None:
    document = JSON().with_variant(Text(), "sqlite")
    return await session.scalar(
        select(UtilityJob)
        .where(
            UtilityJob.job_type == JobType.FILE_METADATA,
            type_coerce(cast(UtilityJob.config, document), JSON)["series_id"].as_integer()
            == series_id,
        )
        .order_by(UtilityJob.created_at.desc(), UtilityJob.id.desc())
        .limit(1)
    )


async def _current_folder_results(
    session: AsyncSession, job: UtilityJob, plan: SeriesEditorPlan
) -> list[_FolderResult]:
    items = list(
        await session.scalars(
            select(UtilityJobItem)
            .where(UtilityJobItem.job_id == job.id)
            .order_by(UtilityJobItem.item_index)
            .limit(51)
        )
    )
    indexed = {json.loads(item.before_state or "{}").get("target_index"): item for item in items}
    targets: list[_FolderResult] = []
    for index, target in enumerate(plan.targets):
        item = indexed.get(index)
        targets.append(
            {
                "directory": target.location.directory,
                "state": item.state
                if item
                else "SKIPPED"
                if target.read.action == "blocked"
                else "COMPLETED"
                if target.read.action == "unchanged"
                else "PENDING",
                "reason": item.error_message if item else target.read.reason,
            }
        )
    return targets


async def editor_job_details(session: AsyncSession, job: UtilityJob) -> dict[str, object]:
    plan = read_editor_plan(json.loads(job.config))
    current = await _current_folder_results(session, job, plan)
    targets = [*plan.previous_results, *current]
    unfinished = sum(row["state"] not in _SETTLED for row in current)
    blocked = sum(row["state"] == ItemState.SKIPPED for row in targets)
    warnings = list(plan.warnings)
    outcome = ["Library changes are saved."]
    if plan.mode != "library_only":
        if not job.is_terminal:
            outcome.append(
                {
                    JobState.QUEUED.value: "File updates are queued.",
                    JobState.PAUSING.value: "Pausing file updates.",
                    JobState.PAUSED.value: "File updates are paused.",
                    JobState.CANCELLING.value: "Stopping file updates.",
                }.get(job.state, "Updating series.json files.")
            )
        else:
            if unfinished:
                outcome.append(
                    f"{unfinished} files need a retry."
                    if unfinished != 1
                    else "1 file needs a retry."
                )
            if blocked:
                outcome.append(
                    f"{blocked} folders were left unchanged."
                    if blocked != 1
                    else "1 folder was left unchanged."
                )
            if (
                not unfinished
                and not blocked
                and targets
                and not warnings
                and job.state == JobState.COMPLETED
            ):
                outcome.append("All eligible series.json files are up to date.")
            elif not targets and not warnings:
                outcome.append("No eligible series.json files.")
    return {
        "library_saved": True,
        "mode": plan.mode,
        "targets": targets,
        "outcome": " ".join(outcome),
        "partial": bool(unfinished or blocked or warnings),
        "retryable": bool(unfinished and job.is_terminal),
        "warnings": warnings,
    }


async def retry_editor_plan(session: AsyncSession, series_id: int, job_id: str) -> SeriesEditorPlan:
    job = await session.get(UtilityJob, job_id)
    if job is None or job.job_type != JobType.FILE_METADATA or not job.is_terminal:
        raise ValueError("Choose a finished or cancelled series metadata job.")
    plan = read_editor_plan(json.loads(job.config))
    if plan.state.series.local_id != series_id:
        raise ValueError("The metadata job belongs to another series.")
    if await read_series_refresh_state(session, series_id, include_issues=False) != plan.state:
        raise ValueError(
            "Library metadata changed. Preview again; retry will not reapply old edits."
        )
    current = await _current_folder_results(session, job, plan)
    remaining = tuple(
        target
        for target, row in zip(plan.targets, current, strict=True)
        if row["state"] not in _SETTLED and target.read.action in {"create", "update"}
    )
    if not remaining:
        raise ValueError("No unfinished approved sidecars remain.")
    previous_results = (
        *plan.previous_results,
        *(row for row in current if row["state"] in _SETTLED),
    )
    return replace(plan, targets=remaining, previous_results=previous_results)
