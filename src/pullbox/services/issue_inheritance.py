"""Resolve editor defaults without turning a series observation into an issue claim."""

from typing import Literal, NamedTuple

from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.publication import (
    INHERITABLE_PUBLICATION_FIELDS,
    PUBLICATION_FIELDS,
    publication_choice,
)
from pullbox.schemas.metadata_sources import EditorSource
from pullbox.schemas.publication import PublicationRead
from pullbox.services.genre_inheritance import inherited_genres
from pullbox.services.label_inheritance import inherited_keywords
from pullbox.services.metadata_editor_origins import inherited_source_label, retained_source
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState


class IssueDefault(NamedTuple):
    value: str
    scope: Literal["series", "stories"]
    source: EditorSource | None

    @property
    def label(self) -> str:
        return inherited_source_label(self.scope, self.source)


def issue_defaults(
    state: SeriesRefreshState, publication: PublicationRead | None
) -> dict[str, IssueDefault]:
    member = state.issues[0]
    protected = set(member.overrides)
    if member.baseline:
        protected.update(o.field for o in member.baseline.origins if o.user_override)
    result: dict[str, IssueDefault] = {}
    baseline = state.series.baseline
    series_sources = (
        {
            o.field: retained_source(o)
            for o in baseline.origins
            if getattr(state.series.values, o.field) == getattr(baseline.values, o.field)
        }
        if baseline
        else {}
    )
    if state.series_imprint:
        result["imprint"] = IssueDefault(
            state.series_imprint, "series", series_sources.get("imprint")
        )
    for key, labels in (
        ("genres", inherited_genres(state)),
        ("keywords", inherited_keywords(state)),
    ):
        if labels and labels.names and labels.source in {"series", "stories"}:
            scope: Literal["series", "stories"] = (
                "series" if labels.source == "series" else "stories"
            )
            result[key] = IssueDefault(
                "\n".join(labels.names),
                scope,
                series_sources.get(key) if scope == "series" else None,
            )
    if publication:
        for key in INHERITABLE_PUBLICATION_FIELDS:
            fact = PUBLICATION_FIELDS[key]
            if fact not in publication.inherited or not (
                value := publication_choice(publication, key)
            ):
                continue
            raw = publication.sources.get(fact)
            source: EditorSource | None = None
            if raw == "locg":
                source = "locg"
            elif raw and raw in MetadataSource:
                source = MetadataSource(raw)
            elif raw == "library":
                source = series_sources.get(key)
            result[key] = IssueDefault(value, "series", source)
    return {
        key: default
        for key, default in result.items()
        if key not in protected and not getattr(member.values, key)
    }
