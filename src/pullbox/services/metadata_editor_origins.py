"""Describe the source of a saved field, never of a value only proposed by review."""

import hmac
import json

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.featured_names import FeaturedNames, ResourceIds
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.publication import PUBLICATION_FIELDS
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataValues
from pullbox.schemas.metadata_sources import (
    ComparisonSource,
    EditorSelection,
    EditorSource,
    FeaturedChoice,
    LocgComparisonSource,
    StructuredRows,
)
from pullbox.schemas.publication import PublicationRead
from pullbox.services.metadata_assembly import missing_metadata_value
from pullbox.services.metadata_series_refresh_state import RefreshEntityState, SeriesRefreshState
from pullbox.services.series_metadata_links import SOURCE_LABELS

type SeriesLinks = tuple[tuple[IdentityNamespace, str, int], ...]


def choice_proof(
    kind: MetadataEntityKind,
    local_id: int,
    field: str,
    value: str,
    source: EditorSource,
    external_id: str = "",
    parent_id: str = "",
    resource_ids: ResourceIds = (),
    *,
    rating_count: int | None = None,
    series_links: SeriesLinks = (),
) -> str:
    """Attest only to the displayed value. This never authorizes an edit or a write."""
    if kind == MetadataEntityKind.STORY_ARC:
        value = " ".join(value.split()) if field == "title" else value.strip()
    # Keep existing proofs stable when there is no vote count to attest.
    if rating_count is not None and (
        kind != MetadataEntityKind.ISSUE
        or field != "community_rating"
        or source != "MetronInfo.xml"
    ):
        raise ValueError("Only a MetronInfo community rating can include a vote count.")
    if (
        kind == MetadataEntityKind.SERIES
        and (isinstance(source, MetadataSource) or source == "locg")
        and not series_links
    ):
        raise ValueError("Reopen the series editor and choose a verified source again.")
    data = json.dumps(
        [
            "editor-choice-v1",
            kind,
            local_id,
            field,
            source,
            external_id,
            parent_id,
            value,
            *resource_ids,
            *([rating_count] if rating_count is not None else []),
            *([sorted(series_links)] if series_links else []),
        ]
    ).encode()
    return hmac.digest(get_application_secret().encode(), data, "sha256").hex()


def featured_choices(
    names: FeaturedNames,
    issue_id: int,
    source: EditorSource,
    external_id: str = "",
    parent_id: str = "",
) -> tuple[FeaturedChoice, ...]:
    return tuple(
        FeaturedChoice(
            kind=kind,
            value=name,
            selection=EditorSelection(
                source=source,
                proof=choice_proof(
                    MetadataEntityKind.ISSUE,
                    issue_id,
                    "main_character_or_team",
                    name,
                    source,
                    external_id,
                    parent_id,
                ),
            ),
        )
        for kind, name in names
    )


def locg_links(state: SeriesRefreshState) -> SeriesLinks:
    """Bind an issue choice to both verified link revisions, even after a same-ID relink."""
    if (edition := state.series.edition) and edition.issue_id == state.issues[0].local_id:
        return (
            (IdentityNamespace.LOCG, f"edition-parent:{edition.parent_id}", edition.event_id),
            (IdentityNamespace.LOCG, f"issue:{edition.external_id}", edition.revision),
        )
    return tuple(
        (ref.namespace, f"{role}:{ref.external_id}", revision)
        for role, entity in (("series", state.series), ("issue", state.issues[0]))
        for ref, _, revision in entity.claims
        if ref.namespace == IdentityNamespace.LOCG and ref in entity.identities
    )


def choice_text(label: str, rows: StructuredRows | None) -> str:
    # A display label alone cannot distinguish a name from its qualifier.
    return json.dumps(rows, sort_keys=True) if rows else label


def sign_comparison(
    row: ComparisonSource | LocgComparisonSource,
    kind: MetadataEntityKind,
    local_id: int,
    external_id: str,
    parent_id: str = "",
    *,
    series_links: SeriesLinks = (),
) -> None:
    row.proofs = {
        field: choice_proof(
            kind,
            local_id,
            field,
            choice_text(value, row.structured.get(field)),
            row.source,
            external_id,
            parent_id,
            row.resource_ids.get(field, ()),
            series_links=series_links,
        )
        for field, value in row.values.items()
        if value
    }


def verified_selection(
    selection: EditorSelection,
    kind: MetadataEntityKind,
    local_id: int,
    field: str,
    value: str,
    identities: tuple[ExternalIdentityRef, ...],
    parents: tuple[ExternalIdentityRef, ...] = (),
    *,
    series_links: SeriesLinks = (),
) -> EditorSource:
    source = selection.source
    external_id = parent_id = ""
    if (
        source == "locg"
        and kind != MetadataEntityKind.SERIES
        and (kind != MetadataEntityKind.ISSUE or len(series_links) != 2)
    ):
        raise ValueError("The LOCG link changed. Reopen the issue editor and choose again.")
    if isinstance(source, MetadataSource) or source == "locg":
        namespace = (
            source.identity_namespace
            if isinstance(source, MetadataSource)
            else IdentityNamespace.LOCG
        )
        external_id = next(
            (ref.external_id for ref in identities if ref.namespace == namespace), ""
        )
        if source == "locg" and kind == MetadataEntityKind.SERIES and not external_id:
            external_id = next(
                (
                    key.removeprefix("edition:")
                    for ns, key, _ in series_links
                    if ns == namespace and key.startswith("edition:")
                ),
                "",
            )
        if kind == MetadataEntityKind.ISSUE:
            parent_id = next((ref.external_id for ref in parents if ref.namespace == namespace), "")
            if source == "locg" and not parent_id:
                parent_id = next(
                    (
                        key.removeprefix("edition-parent:")
                        for ns, key, _ in series_links
                        if ns == namespace and key.startswith("edition-parent:")
                    ),
                    "",
                )
        if not external_id or (kind == MetadataEntityKind.ISSUE and not parent_id):
            raise ValueError(
                "The provider link changed. Reopen the editor and choose a source again."
            )
    expected = choice_proof(
        kind,
        local_id,
        field,
        value,
        source,
        external_id,
        parent_id,
        selection.resource_ids,
        rating_count=selection.rating_count,
        series_links=series_links if isinstance(source, MetadataSource) or source == "locg" else (),
    )
    if not value or not hmac.compare_digest(expected, selection.proof):
        if kind == MetadataEntityKind.SERIES and (
            isinstance(source, MetadataSource) or source == "locg"
        ):
            raise ValueError(
                "The provider links or selected value changed. Reopen the editor and "
                "choose a source again, or enter the value manually."
            )
        raise ValueError(
            "This value no longer matches the selected source. Choose it again or edit it manually."
        )
    return source


def retained_source(origin: FieldOrigin | None) -> EditorSource | None:
    if origin is None:
        return None
    if len(origin.embedded_documents) == 1:
        return origin.embedded_documents[0]
    return origin.copied_from or origin.source


def _source_label(source: EditorSource) -> str:
    if source == "locg":
        return "LOCG"
    return SOURCE_LABELS[source] if isinstance(source, MetadataSource) else source


def inherited_source_label(scope: str, source: EditorSource | None) -> str:
    return scope.title() if not source else f"{scope.title()} ({_source_label(source)})"


def origin_label(origin: FieldOrigin) -> str | None:
    if origin.pinned_from:
        return inherited_source_label(origin.pinned_from, origin.copied_from)
    if origin.copied_from is not None:
        return _source_label(origin.copied_from)
    if origin.source is not None:
        return SOURCE_LABELS[origin.source]
    if origin.passive_release is not None:
        return "LOCG release context"
    if origin.embedded_documents:
        return " and ".join(origin.embedded_documents)
    if origin.derivation is not None:
        return {
            "catalog": "Pullbox (issue catalog)",
            "lifecycle": "Pullbox (publication history)",
            "classification": "Pullbox (series classification)",
            "normalization": "Pullbox (normalized value)",
        }[origin.derivation]
    return None


def publication_source(facts: PublicationRead, field: str) -> str | None:
    source = facts.sources.get(PUBLICATION_FIELDS[field])
    if source == "corroborated":
        return "Verified providers"
    if source == "legacy":
        return "Derived from library classification"
    if source in {"import", "locg"}:
        return {"import": "Import", "locg": "LOCG"}[source]
    if source and source in MetadataSource:
        return SOURCE_LABELS[MetadataSource(source)]
    return None


def accepted_label(origin: FieldOrigin | None) -> str:
    """A lock controls replacement, not attribution. Unknown history is not a manual edit."""
    if origin:
        if label := origin_label(origin):
            return label
        if origin.user_override or origin.provider_managed:
            return "Custom"
    return "Library"


def saved_field_sources(state: RefreshEntityState) -> dict[str, str]:
    baseline = state.baseline
    origins = {o.field: o for o in baseline.origins} if baseline else {}
    labels: dict[str, str] = {}
    for key in MetadataValues.model_fields:
        current = getattr(state.values, key)
        if missing_metadata_value(current):
            continue
        origin = origins.get(key) if baseline and current == getattr(baseline.values, key) else None
        if key in state.overrides and not origin:
            labels[key] = "Custom"
        else:
            labels[key] = accepted_label(origin)
    return labels
