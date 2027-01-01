"""Structured export fields preserve scope, identity and list boundaries."""

import csv
import json
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import Issue, IssueContent, Series
from pullbox.models.content_attribution import ContentAppearance, ContentCredit, ContentLabel
from pullbox.models.creator import Creator, IssueCreator
from pullbox.models.issue import IssueAppearance, IssueArcReference, IssueUniverse
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcResolutionState
from pullbox.services.metadata_issue_labels import label_ids, write_labels
from pullbox.utilities.executors.export_library import export_records_csv, export_records_json
from pullbox.utilities.export_catalog import export_records, export_scope, field_groups


def test_relationship_scope_and_legacy_strategies() -> None:
    exposed = {f["key"]: f for g in field_groups() for f in g["fields"]}
    for key in ("series_genres", "series_keywords"):
        assert "series" in exposed[key]["scopes"] and exposed[key]["provenance"]
    for key in (
        "genres",
        "keywords",
        "creators",
        "characters",
        "character_profiles",
        "team_profiles",
        "location_profiles",
        "universe_profiles",
        "teams",
        "locations",
        "universes",
        "story_titles",
        "reprints",
        "stories",
        "story_arcs",
        "arc_memberships",
        "variants",
        "digital_cover",
    ):
        assert set(exposed[key]["scopes"]) == {"issues", "owned", "files"}
        with pytest.raises(ValueError):
            export_scope([key], "series")
    assert export_scope(["digital_cover"], None) == "files"
    assert not exposed["character_profiles"]["provenance"]
    for key in ("team_profiles", "location_profiles", "universe_profiles"):
        assert not exposed[key]["provenance"]
    assert exposed["characters"]["provenance"]
    assert export_scope(["creators", "digital_cover"], None) == "issues"


@pytest.mark.asyncio
async def test_protected_genre_blank_blocks_inheritance(db_session: AsyncSession) -> None:
    from datetime import UTC, datetime

    from pullbox.core.metadata_identity import MetadataEntityKind
    from pullbox.models.metadata_baseline import IssueMetadataBaseline
    from pullbox.schemas.metadata_snapshot import (
        FieldOrigin,
        MetadataSnapshot,
        MetadataValues,
        field_domain,
    )

    series = Series(title="Test", sort_title="test")
    db_session.add(series)
    await db_session.flush()
    issue = Issue(series_id=series.id, issue_number=1)
    db_session.add(issue)
    await db_session.flush()
    kind = MetadataEntityKind.ISSUE
    snapshot = MetadataSnapshot(
        entity_kind=kind,
        identities=(),
        values=MetadataValues(),
        origins=(
            FieldOrigin(
                field="genres",
                domain=field_domain(kind, "genres"),
                user_override=True,
                observed_at=datetime.now(UTC),
            ),
        ),
    )
    db_session.add(
        IssueMetadataBaseline(
            issue_id=issue.id, revision=1, snapshot_json=snapshot.model_dump_json()
        )
    )
    await write_labels(db_session, {(series.id, "genres"): ("Crime",)}, series=True)
    await db_session.flush()
    assert await export_records(db_session, ["genres", "genres_source"], "issues") == [
        {"genres": [], "genres_source": "Protected blank"}
    ]


@pytest.mark.asyncio
async def test_related_values_preserve_names_roles_and_chapters_in_both_formats(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    db = db_session
    series = Series(title="Test", sort_title="test")
    author = Creator(name="Lee, Sam | Jr.")
    arc = StoryArc(name="A / B")
    db.add_all([series, author, arc])
    await db.flush()
    book = Issue(series_id=series.id, issue_number=1)
    other = Issue(series_id=series.id, issue_number=2)
    db.add_all([book, other])
    await db.flush()
    db.add_all(
        [
            IssueCreator(issue_id=book.id, creator_id=author.id, role="writer, artist"),
            IssueAppearance(issue_id=book.id, kind="characters", name="Smith, James", position=0),
            IssueAppearance(issue_id=book.id, kind="teams", name="A | B", position=0),
            IssueUniverse(issue_id=book.id, position=0, name="Earth", designation="616"),
            IssueStoryArc(
                story_arc_id=arc.id,
                issue_id=book.id,
                sequence_number=1,
                source_ordinal=1,
                resolution_state=StoryArcResolutionState.RESOLVED,
            ),
            IssueStoryArc(
                story_arc_id=arc.id,
                issue_id=other.id,
                sequence_number=2,
                source_ordinal=2,
                resolution_state=StoryArcResolutionState.RESOLVED,
                evidence={"catalog_review_required": True},
            ),
            IssueArcReference(issue_id=other.id, position=0, name="Other", arc_position=3),
        ]
    )
    await write_labels(
        db, {(series.id, "genres"): ("Horror",), (series.id, "keywords"): ("Dark",)}, series=True
    )
    await write_labels(db, {(book.id, "genres"): ("Crime",)}, series=False)
    await db.flush()
    fields = [
        "creators",
        "characters",
        "teams",
        "team_profiles",
        "location_profiles",
        "universe_profiles",
        "locations",
        "universes",
        "series_genres",
        "genres",
        "genres_source",
        "keywords",
        "keywords_source",
        "story_arcs",
        "story_arcs_source",
        "arc_memberships",
    ]
    rows = await export_records(db, fields, "issues")
    one, two = rows
    assert one["creators"] == [{"name": author.name, "roles": ["artist", "writer"]}]
    assert one["characters"] == ["Smith, James"] and one["teams"] == ["A | B"]
    assert one["universes"] == [{"name": "Earth", "designation": "616"}]
    assert one["universe_profiles"] == one["universes"]
    assert one["team_profiles"] == [{"name": "A | B"}]
    assert one["location_profiles"] == two["team_profiles"] == []
    assert one["series_genres"] == two["genres"] == ["Horror"]
    assert one["genres"] == ["Crime"] and two["genres_source"] == "Series"
    assert one["keywords"] == ["Dark"] and one["keywords_source"] == "Series"
    assert one["arc_memberships"] == [{"name": "A / B", "position": 1, "total": 2}]
    assert one["story_arcs"] == [{"name": "A / B", "position": 1}]
    assert one["story_arcs_source"] == "Tracked story arcs"
    assert two["arc_memberships"] == two["creators"] == one["locations"] == []
    assert two["story_arcs"] == [{"name": "Other", "position": 3}]
    flat = tmp_path / "result.csv"
    nested = tmp_path / "result.json"
    export_records_csv(rows, fields, flat)
    export_records_json(rows, fields, nested)
    decoded = json.loads(nested.read_text())
    with flat.open(encoding="utf-8-sig", newline="") as csv_file:
        cells = list(csv.DictReader(csv_file))
    assert len(cells) == len(decoded) == 2
    for item, line in zip(decoded, cells, strict=True):
        for key in fields:
            if key.endswith("_source"):
                assert (item[key] or "") == line[key]
            else:
                assert isinstance(item[key], list) and json.loads(line[key]) == item[key]
    assert decoded[0]["creators"] == one["creators"]
    assert await export_records(db, ["series_genres"], "series") == [{"series_genres": ["Horror"]}]


@pytest.mark.asyncio
async def test_story_export_keeps_preview_cast_separate_and_ignores_wrong_identity(
    db_session: AsyncSession,
) -> None:
    db = db_session
    series = Series(title="Run", sort_title="run")
    db.add(series)
    await db.flush()
    book = Issue(series_id=series.id, issue_number=1)
    db.add(book)
    await db.flush()
    claim = dict(
        identity_namespace="gcd", verification_state="verified", evidence_kind="provider_result"
    )
    db.add_all(
        [
            SeriesExternalIdentity(series_id=series.id, external_id="9", **claim),
            IssueExternalIdentity(issue_id=book.id, external_id="22", **claim),
        ]
    )

    def entry(key: int, kind: str, owner: str = "22", parent: str = "9") -> IssueContent:
        return IssueContent(
            issue_id=book.id,
            source="gcd_local",
            issue_external_id=owner,
            series_external_id=parent,
            external_id=str(key),
            sequence_number=key,
            content_kind=kind,
            content_type="comic story" if kind == "story" else "story excerpt",
            title_inferred=False,
            page_count_uncertain=False,
        )

    main = entry(1, "story")
    preview = entry(2, "preview")
    db.add_all([preview, main, entry(3, "story", "23"), entry(4, "story", parent="8")])
    await db.flush()
    labels = await label_ids(db, {"Crime"})
    db.add_all(
        [
            ContentLabel(content_id=main.id, kind="genres", position=0, label_id=labels["Crime"]),
            ContentAppearance(
                content_id=preview.id,
                kind="characters",
                position=0,
                external_id="3",
                resource_external_id="45",
                name="Guest",
                role="cameo",
            ),
            ContentCredit(content_id=preview.id, position=0, role="writer", literal_text="Fox"),
        ]
    )
    await db.flush()
    (result,) = await export_records(
        db, ["stories", "genres", "genres_source", "characters", "creators"], "issues"
    )
    assert result["characters"] == result["creators"] == []
    story, extra = result["stories"]
    assert story["title"] is None and story["kind"] == "story"
    assert story["genres"] == result["genres"] == ["Crime"] and result["genres_source"] == "Stories"
    assert extra["type"] == "story excerpt" and extra["kind"] == "preview"
    assert extra["appearances"][0]["role"] == "cameo" and extra["credits"][0]["name"] == "Fox"
    assert not db.dirty
