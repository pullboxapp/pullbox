"""Resolve editor defaults without turning a series observation into an issue claim."""

from typing import Literal, NamedTuple

import structlog

from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.operation_logging import trace_fields
from pullbox.core.publication import (
    INHERITABLE_PUBLICATION_FIELDS,
    PUBLICATION_FIELDS,
    publication_choice,
)
from pullbox.core.publication_colors import series_color_defaults
from pullbox.core.publication_dimensions import normalize_dimensions
from pullbox.core.publication_stock import series_stock_defaults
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
    derived: bool = False
    corroborated: bool = False

    @property
    def label(self) -> str:
        if self.corroborated:
            return "Series (verified providers)"
        if self.derived:
            return "Series (derived from library classification)"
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
    series = state.series.values
    if member.values.black_and_white is not None or "black_and_white" in protected:
        protected.add("interior_color")
    for key, palette in series_color_defaults(series.color).items():
        result[key] = IssueDefault(palette, "series", series_sources.get("color"))
    for key, material in series_stock_defaults(series.paper_stock).items():
        result[key] = IssueDefault(material, "series", series_sources.get("paper_stock"))
    if size := normalize_dimensions(series.dimensions):
        result["dimensions"] = IssueDefault(size, "series", series_sources.get("dimensions"))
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
            if fact not in publication.inherited or fact in publication.conflicts:
                continue
            if not (value := publication_choice(publication, key)):
                continue
            raw = publication.sources.get(fact)
            source: EditorSource | None = None
            if raw == "locg":
                source = "locg"
            elif raw and raw in MetadataSource:
                source = MetadataSource(raw)
            elif raw == "library":
                source = series_sources.get(key)
            result[key] = IssueDefault(
                value, "series", source, derived=raw == "legacy", corroborated=raw == "corroborated"
            )
    defaults = {
        key: default
        for key, default in result.items()
        if key not in protected and not getattr(member.values, key)
    }
    if defaults:
        structlog.get_logger(__name__).debug(
            "metadata_inheritance_projected",
            **trace_fields(),
            series_id=state.series.local_id,
            issue_id=member.local_id,
            field_count=len(defaults),
            inherited_fields=",".join(f"{key}:{defaults[key].scope}" for key in sorted(defaults)),
        )
    return defaults
