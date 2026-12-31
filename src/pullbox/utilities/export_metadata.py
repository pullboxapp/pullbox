"""Read effective metadata for exports without running refresh or opening comic files."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from itertools import batched
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import lazyload

from pullbox.core.countries import country_code
from pullbox.core.languages import language_code
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.core.metadata_plain_text import plain_description
from pullbox.core.publication import PUBLICATION_FIELDS, normalize, publication_label
from pullbox.core.publication_colors import COLOR_OPTIONS, interior_color
from pullbox.core.publication_dimensions import normalize_dimensions
from pullbox.core.publication_frequency import normalize_frequency
from pullbox.core.publication_stock import STOCK_OPTIONS, stock_choice
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueCoverBrand
from pullbox.models.publisher import Imprint, Publisher
from pullbox.schemas.metadata_snapshot import ContentRating, MetadataValues
from pullbox.services.arc_inheritance import inherited_arcs
from pullbox.services.issue_inheritance import issue_defaults
from pullbox.services.issue_number_consolidation import consolidate
from pullbox.services.metadata_baselines import load_metadata_baselines
from pullbox.services.metadata_editions import EDITION_FIELDS, read_editions
from pullbox.services.metadata_editor_origins import publication_source, saved_field_sources
from pullbox.services.metadata_imprints import saved_imprint
from pullbox.services.metadata_issue_labels import read_labels
from pullbox.services.metadata_series_refresh_state import RefreshEntityState, SeriesRefreshState
from pullbox.services.publication_classification import PublicationTarget, classifications
from pullbox.services.publisher_registry import publisher_names
from pullbox.utilities.export_relationships import SUBJECT_PROFILES, issue_lists
from pullbox.utilities.export_stories import read_contents

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.publisher_names import PublisherNames
    from pullbox.schemas.publication import PublicationRead
    from pullbox.services.metadata_baselines import SavedMetadataBaseline
    from pullbox.utilities.export_links import Links

type Data = dict[str, Any]


def _entity(
    row: Issue | Series, saved: SavedMetadataBaseline | None, updates: Data
) -> RefreshEntityState:
    snapshot = saved.snapshot if saved else None
    values = (snapshot.values if snapshot else MetadataValues()).model_copy(update=updates)
    if isinstance(row, Issue):
        values, snapshot = consolidate(values, snapshot)
    return RefreshEntityState(
        local_id=row.id,
        values=values,
        baseline=snapshot,
        baseline_revision=saved.revision if saved else 0,
        claims=(),
        event_id=0,
        comicvine_id=row.comicvine_id,
        overrides=frozenset(o.field for o in snapshot.origins if o.user_override)
        if snapshot
        else frozenset(),
    )


def _source_columns(
    state: RefreshEntityState, fields: set[str], labels: dict[str, str], values: Data
) -> Data:
    result: Data = {}
    for key in fields:
        field = {
            "creators": "credits",
            "release_date": "cover_date",
            "catalog_page_count": "page_count",
            "issue_designation": "issue_designation",
            "issue_number_text": "issue_number_text",
        }.get(key, key.removeprefix("series_").removeprefix("issue_"))
        if key == "series_issue_count":
            field = "issue_count"
        value = values.get(key, getattr(state.values, field, None))
        if value is not None and value != []:
            result[key + "_source"] = labels.get(field) or (
                "Custom" if field in state.overrides else "Library"
            )
        elif field in state.overrides:
            result[key + "_source"] = "Protected blank"
    return result


async def _parents(
    session: AsyncSession, ids: set[int], names: PublisherNames, sources: set[str], fields: set[str]
) -> tuple[dict[int, SeriesRefreshState], dict[int, Data]]:
    parents: dict[int, SeriesRefreshState] = {}
    result: dict[int, Data] = {}
    for batch in batched(ids, 400):
        saved = await load_metadata_baselines(session, MetadataEntityKind.SERIES, set(batch))
        labels = (
            await read_labels(session, list(batch), series=True)
            if fields & {"genres", "keywords", "series_genres", "series_keywords"}
            else {}
        )
        rows = await session.execute(
            select(Series, Publisher.name, Imprint.name, Imprint.publisher_id)
            .options(lazyload("*"))
            .outerjoin(Publisher, Publisher.id == Series.publisher_id)
            .outerjoin(Imprint, Imprint.id == Series.imprint_id)
            .where(Series.id.in_(batch))
        )
        for row, publisher, label, owner in rows:
            baseline = saved.get(row.id)
            imprint = saved_imprint(
                names, publisher, label, baseline.snapshot if baseline else None
            )
            inherited = (
                names.imprint(publisher, imprint)
                if publisher and imprint and owner == row.publisher_id
                else None
            )
            parent = _entity(
                row,
                baseline,
                dict(
                    title=row.title,
                    sort_title=row.sort_title,
                    description=row.description,
                    year_start=row.year_start,
                    year_end=row.year_end,
                    volume_count=row.volume_count,
                    issue_count=row.issue_count,
                    country=row.country,
                    language=row.language,
                    publication_frequency=row.publication_frequency,
                    status=row.status.value,
                    publisher=publisher,
                    imprint=imprint,
                    color=row.color,
                    dimensions=row.dimensions,
                    paper_stock=row.paper_stock,
                    binding=row.binding,
                    series_type=row.series_type.value,
                    genres=tuple(labels.get((row.id, "genres"), ())) or None,
                    keywords=tuple(labels.get((row.id, "keywords"), ())) or None,
                ),
            )
            parents[row.id] = SeriesRefreshState(parent, (), (), series_imprint=inherited)
            data: Data = {
                "series_imprint": inherited or imprint,
                "series_genres": list(parent.values.genres or ()),
                "series_keywords": list(parent.values.keywords or ()),
                "series_description": plain_description(parent.baseline, row.description),
            }
            data.update(_source_columns(parent, sources, saved_field_sources(parent), data))
            result[row.id] = data
    return parents, result


def _issue_data(
    state: SeriesRefreshState, facts: PublicationRead, sources: set[str], creators: list[Data]
) -> Data:
    member = state.issues[0]
    v = member.values
    labels = saved_field_sources(member)
    defaults = issue_defaults(state, facts)
    inherited = inherited_arcs(member)
    if inherited:
        labels["story_arcs"] = "Tracked story arcs"
    data: Data = {
        "creators": creators,
        "universes": [u.model_dump() for u in v.universes or ()],
        "story_arcs": [arc.model_dump() for arc in inherited or v.story_arcs or ()],
        "arc_memberships": [
            {"name": c.name, "position": c.position, "total": c.total}
            for c in member.tracked_chapters
        ],
        **{
            key: list(getattr(v, key) or ())
            for key in (
                "story_titles",
                "reprints",
                "characters",
                "teams",
                "locations",
                "genres",
                "keywords",
            )
        },
        "alternative_number": v.alternative_number,
        "issue_description": plain_description(member.baseline, v.description),
        "catalog_page_count": v.page_count
        if isinstance(v.page_count, int)
        else str(v.page_count)
        if v.page_count is not None
        else None,
        "cover_brands": list(v.cover_brands or ()),
        "issue_imprint": v.imprint,
        "isbn": v.isbn,
        "upc": v.upc,
        "gtin": v.gtin,
        "prices": [p.label() for p in v.prices or ()],
        "dimensions": normalize_dimensions(v.dimensions) or v.dimensions,
        "cover_color": v.cover_color,
        "interior_color": interior_color(v.interior_color, v.black_and_white),
        "cover_type": v.cover_type,
        "paper_stock": v.paper_stock,
    }
    if "black_and_white" in labels:
        labels["interior_color"] = labels["black_and_white"]
    if normalize(construction=v.cover_type).construction:
        data["cover_type"] = None
    for key in STOCK_OPTIONS:
        if raw := data[key]:
            data[key] = stock_choice(key, raw) or raw
    for key, default in defaults.items():
        column = "issue_imprint" if key == "imprint" else key
        if column in data:
            data[column] = (
                default.value.split("\n") if key in {"genres", "keywords"} else default.value
            )
            labels[key] = default.label
    for key, options in COLOR_OPTIONS.items():
        if color := data[key]:
            data[key] = options.get(color, color)
    for key, fact in PUBLICATION_FIELDS.items():
        value = getattr(facts, fact)
        if not value or key == "publishing_format":
            continue
        if fact in facts.inherited:
            if fact in facts.conflicts or key in member.overrides:
                continue
            if key in defaults:
                labels[key] = defaults[key].label
            elif isinstance(value, tuple) and len(value) > 1:
                labels[key] = "Series"
            else:
                continue
        elif label := publication_source(facts, key):
            labels.setdefault(key, label)
        if isinstance(value, tuple):
            data[key] = [publication_label(code) for code in value]
        elif isinstance(value, str):
            data[key] = publication_label(value)
        else:
            data[key] = value
    data.update(_source_columns(member, sources, labels, data))
    return data


async def metadata_rows(
    session: AsyncSession,
    series_ids: set[int],
    issue_ids: set[int],
    series_sources: set[str],
    issue_sources: set[str],
    fields: set[str],
    series_links: Links,
    issue_links: Links,
) -> tuple[dict[int, Data], dict[int, Data]]:
    names = await publisher_names(session)
    parents, series_data = await _parents(session, series_ids, names, series_sources, fields)
    issues: dict[int, Data] = {}
    for batch in batched(issue_ids, 400):
        saved = await load_metadata_baselines(session, MetadataEntityKind.ISSUE, set(batch))
        rows = (
            await session.execute(
                select(Issue, Imprint.name)
                .options(lazyload("*"))
                .outerjoin(Imprint, Imprint.id == Issue.imprint_id)
                .where(Issue.id.in_(batch))
            )
        ).all()
        targets = []
        for row, _ in rows:
            run = parents[row.series_id].series.values
            targets.append(
                PublicationTarget(
                    row.series_id, run.series_type or "", run.binding, row.id, row.issue_type
                )
            )
        facts = await classifications(session, targets, editor=True, issue_values=saved)
        brands: dict[int, list[str]] = defaultdict(list)
        for iid, name in await session.execute(
            select(IssueCoverBrand.issue_id, IssueCoverBrand.name)
            .where(IssueCoverBrand.issue_id.in_(batch))
            .order_by(IssueCoverBrand.issue_id, IssueCoverBrand.position)
        ):
            brands[iid].append(name)
        editions = await read_editions(session, list(batch))
        related, chapters = await issue_lists(session, list(batch), fields, baselines=saved)
        entries, consensus = (
            await read_contents(
                session,
                {row.id: row.series_id for row, _ in rows},
                series_links,
                issue_links,
                include_entries="stories" in fields,
            )
            if fields & {"stories", "genres", "keywords"}
            else ({}, {})
        )
        for (row, label), publication in zip(rows, facts, strict=True):
            parent = parents[row.series_id]
            baseline = saved.get(row.id)
            previous = baseline.snapshot if baseline else None
            imprint = saved_imprint(names, parent.series.values.publisher, label, previous)
            rating = previous.values.content_rating if previous else None
            if not row.content_rating:
                rating = None
            elif not rating or (rating.label, rating.normalized) != (
                row.content_rating,
                row.age_classification,
            ):
                rating = ContentRating.model_validate(
                    {"label": row.content_rating, "classification": row.age_classification}
                )
            edition = editions.get(row.id, {})
            member = _entity(
                row,
                baseline,
                dict(
                    title=row.title,
                    description=row.description,
                    issue_number_text=row.effective_issue_number_text,
                    alternative_number=row.alternative_number,
                    legacy_number=row.legacy_number,
                    cover_date=row.release_date,
                    store_date=row.store_date,
                    publication_date=row.publication_date,
                    foc_date=row.foc_date,
                    content_rating=rating,
                    page_count=row.catalog_pages,
                    indicia_publisher=row.indicia_publisher,
                    publication_frequency=row.publication_frequency,
                    cover_brands=tuple(brands[row.id]) or None,
                    imprint=imprint or (previous.values.imprint if previous else None),
                    black_and_white=row.black_and_white,
                    **{
                        k: related.get(row.id, {}).get(k)
                        for k in (
                            "credits",
                            "characters",
                            "teams",
                            "locations",
                            "universes",
                            "story_titles",
                            "reprints",
                            "genres",
                            "keywords",
                            "story_arcs",
                        )
                    },
                    **{key: edition.get(key) for key in EDITION_FIELDS},
                ),
            )
            story = consensus.get(row.id)
            member = replace(
                member,
                tracked_chapters=tuple(chapters.get(row.id, ())),
                story_genres=story.genres if story else (),
                story_keywords=story.keywords if story else (),
            )
            state = SeriesRefreshState(
                parent.series, (member,), (), series_imprint=parent.series_imprint
            )
            issues[row.id] = _issue_data(
                state, publication, issue_sources, related.get(row.id, {}).get("creators", [])
            )
            for key in fields & (SUBJECT_PROFILES.keys() | {"character_profiles"}):
                issues[row.id][key] = related[row.id][key]
            if "stories" in fields:
                issues[row.id]["stories"] = entries.get(row.id, [])
    return series_data, issues


def normalized(key: str, value: Any) -> Any:
    if key == "series_language":
        return language_code(value) or value
    if key == "series_country":
        return country_code(value) or value
    if key in {"issue_publication_frequency", "series_publication_frequency"}:
        return normalize_frequency(value)
    return value
