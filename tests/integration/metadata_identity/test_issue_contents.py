"""One catalog occurrence is not a new library issue or an issue-level summary."""

import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models import Issue
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.gcd_local_database import validate_candidate
from pullbox.schemas.metadata_sources import SourceCapability
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
from tests.api.test_gcd_local import gcd_dump
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.unit.test_metadata_discovery import registration, runtime


def catalog(path):
    gcd_dump(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        UPDATE gcd_issue SET id=9000,number='1' WHERE id=10;
        CREATE TABLE gcd_story_type (id INTEGER PRIMARY KEY, name TEXT);
        INSERT INTO gcd_story_type VALUES (6,'cover'),(19,'comic story'),(10,'illustration');
        CREATE TABLE gcd_story (
            id INTEGER PRIMARY KEY, issue_id INTEGER, sequence_number INTEGER,
            type_id INTEGER, title TEXT, title_inferred INTEGER, page_count NUMERIC,
            page_count_uncertain INTEGER, feature TEXT, synopsis TEXT, first_line TEXT,
            job_number TEXT, notes TEXT, deleted INTEGER DEFAULT 0);
        CREATE INDEX by_issue ON gcd_story (issue_id);
        INSERT INTO gcd_story VALUES
            (102,9000,0,6,'',0,1,0,'','','','','',0),
            (101,9000,1,19,'Interlude',1,2.125,1,'Hero','Story summary','First','001','Note',0),
            (103,9000,2,10,'Interlude',0,NULL,0,'','','','','',0),
            (104,9000,3,19,'Deleted',0,2,0,'','','','','',1),
            (105,11,1,19,'Wrong issue',0,3,0,'','','','','',0);
        """)
    return path


async def registry(path):
    source = Source.GCD_LOCAL
    adapter = GcdLocalSource(await validate_candidate(str(path)))
    return MetadataSourceRegistry(
        [runtime(source, revision=1)],
        gcd_api_enabled=False,
        factories={source: registration(adapter, capabilities=list(SourceCapability))},
    )


async def refresh(factory, issue_id, path, *, commit=True):
    sources = await registry(path)
    async with factory() as session:
        result = await refresh_issue_from_sources(
            session, issue_id, gcd_api_enabled=False, registry=sources
        )
        assert not result.outcomes
        if commit:
            await session.commit()
        else:
            await session.rollback()


async def records(factory):
    from pullbox.models import IssueContent

    async with factory() as session:
        return (
            await session.scalars(
                select(IssueContent).order_by(
                    IssueContent.sequence_number, IssueContent.external_id
                )
            )
        ).all()


def api_profile(stories):
    from pullbox.providers.metadata.gcd_api_normalization import issue_detail

    return issue_detail({"id": 9000, "series": {"id": 2999}, "number": "1", "stories": stories})


def api_story():
    return {
        "id": 101,
        "type": {"id": 19, "name": "comic story"},
        "sequence_number": 1,
        "title": "An interlude",
        "page_count": "2.125",
        "genre": "Fantasy; Adventure",
        "feature": "Hero",
        "script": ["Pat", "Jo (as J.)"],
        "pencils": ["Kim"],
        "characters": "Hero [Alex]; Visitor",
        "synopsis": "Inside the story",
        "notes": "A story note",
        "job_number": "001",
        "first_line": "Hello",
        "keywords": ["Magic"],
    }


@pytest.mark.parametrize(
    "entries",
    [
        [{**api_story(), "title_inferred": True}],
        [{**api_story(), "title": ""}],
        [{**api_story(), "title": "Untitled"}],
        [{**api_story(), "title": "[Untitled]"}],
        [{**api_story(), "type": {"id": 6, "name": "cover"}}],
        [{**api_story(), "type": {"id": 9, "name": "preview"}}],
        [api_story(), {**api_story(), "id": 102, "sequence_number": 2}],
        [api_story(), {**api_story(), "id": 102, "sequence_number": 2, "title": ""}],
    ],
)
def test_ambiguous_or_inferred_story_is_not_an_issue_title(entries):
    from pullbox.services.issue_editor_sources import _values

    profile = api_profile(entries)
    assert profile.indexed_contents
    assert "title" not in _values(profile)


def test_retained_title_never_overrules_an_index_or_revives_a_placeholder():
    from pullbox.services.issue_editor_sources import _values

    entries = [
        {**api_story(), "title": ""},
        {**api_story(), "id": 102, "sequence_number": 2, "title": "New Costume, Who Dis?"},
    ]
    profile = api_profile(entries)
    profile.story_title_choice = "New Costume, Who Dis?"
    assert "title" not in _values(profile)
    profile.indexed_contents = None
    assert _values(profile)["title"] == "New Costume, Who Dis?"
    profile.story_title_choice = "Untitled"
    assert "title" not in _values(profile)
    profile.title = "Untitled"
    assert _values(profile)["title"] == "Untitled"


def test_gcd_comic_title_with_text_story_requires_an_explicit_comic_title():
    from pullbox.services.issue_editor_sources import _values

    prose = {
        **api_story(),
        "id": 102,
        "sequence_number": 2,
        "type": {"id": 21, "name": "text story"},
        "title": "Prose",
    }
    assert _values(api_profile([api_story(), prose]))["title"] == "An interlude"
    assert "title" not in _values(api_profile([prose]))
    assert not api_profile([prose]).featured_names
    for invalid in ({"title": ""}, {"title_inferred": True}):
        assert "title" not in _values(api_profile([{**api_story(), **invalid}, prose]))


def test_cached_gcd_text_cast_does_not_reappear_as_a_main_character():
    import json

    from pullbox.schemas.metadata_sources import MetadataFetch, ProviderIssueRead, SourceStatus
    from pullbox.services.metadata_read_cache import _cache_payload, _from_cache

    prose = {
        **api_story(),
        "id": 102,
        "sequence_number": 2,
        "type": {"id": 21, "name": "text story"},
        "characters": "Guest",
    }
    profile = api_profile([api_story(), prose])
    model = MetadataFetch[ProviderIssueRead]
    raw = json.loads(_cache_payload(model(status=SourceStatus.OK, data=profile)))
    raw["data"]["featured_names"].append(["appearance", "Guest"])
    restored = _from_cache(model, raw).data
    assert restored.featured_names == (("appearance", "Visitor"),)
    assert restored.indexed_contents[1].cast_text == "Guest"


@pytest.mark.parametrize("source", list(Source))
def test_classified_story_title_choice_is_provider_independent(source):
    from pullbox.core.metadata_identity import MetadataEntityKind
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
    from pullbox.services.issue_editor_sources import _values
    from pullbox.services.metadata_assembly import fill_issue_title

    profile = api_profile([api_story()]).model_copy(
        update={"source": source, "identity_namespace": source.identity_namespace}
    )
    assert _values(profile)["title"] == "An interlude"
    blank = MetadataSnapshot(
        entity_kind=MetadataEntityKind.ISSUE, identities=(), values=MetadataValues()
    )
    filled = fill_issue_title(blank, [profile], [runtime(source, revision=1).policy])
    assert filled.values.title == "An interlude"
    assert filled.origins[0].copied_from == source and filled.origins[0].story_title_fallback
    profile.title = "Issue title"
    assert _values(profile)["title"] == "Issue title"


@pytest.mark.parametrize("priority,expected", [(1, "LOCG story"), (3, "An interlude")])
def test_core_priority_breaks_ties_between_qualifying_stories(priority, expected):
    from pullbox.core.metadata_identity import MetadataEntityKind
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
    from pullbox.schemas.metadata_sources import LocgPriority, MetadataDomain
    from pullbox.services.metadata_assembly import fill_issue_title

    policy = runtime(Source.GCD_API_V2, revision=1).policy
    policy.priority = 2
    policy.domain_priorities = {}
    policy.locg_priority = LocgPriority(
        priority=4, domain_priorities={MetadataDomain.CORE: priority}
    )
    blank = MetadataSnapshot(
        entity_kind=MetadataEntityKind.ISSUE, identities=(), values=MetadataValues()
    )
    filled = fill_issue_title(
        blank, [api_profile([api_story()])], [policy], locg_title="LOCG story"
    )
    assert filled.values.title == expected


@pytest.mark.parametrize(
    "bad",
    [
        {"id": 101},
        {"sequence_number": 1},
        {"type": None},
        {"page_count": "0.1234"},
        {"id": False},
        {"sequence_number": False},
        {"issue": {"id": 8099}},
        {"title": "hidden\x00tail"},
        {"script": ["Pat", {"name": "Other"}]},
    ],
)
def test_incomplete_api_story_index_is_not_partially_applied(bad):
    second = {**api_story(), "id": 102, "sequence_number": 2, **bad}
    detail = api_profile([api_story(), second])
    assert detail.external_id == "9000" and detail.indexed_contents is None
    assert api_profile([api_story()]).indexed_contents


async def test_gcd_api_stories_survive_cache_and_coexist_with_the_local_index(
    identity_probe_db, tmp_path
):
    from pydantic import SecretStr

    from pullbox.models import ContentAppearance, ContentCredit, ContentLabel
    from pullbox.services.metadata_read_cache import MetadataReadCache
    from pullbox.services.metadata_sources import SourceRuntime
    from tests.integration.metadata_identity.test_issue_refresh import IssueAdapter, reader

    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    await refresh(factory, issue_id, catalog(tmp_path / "gcd.db"))
    cover = {"id": 102, "sequence_number": 0, "type": {"id": 6, "name": "cover"}}
    source = Source.GCD_API_V2
    adapter = IssueAdapter(api_profile([api_story(), cover]))
    client = reader(adapter, gcd_api_enabled=True)
    client.runtime[source] = SourceRuntime(client.runtime[source].policy, SecretStr("test-token"))
    client.read_cache = MetadataReadCache(factory)

    async def refresh_api(cached):
        async with factory() as db:
            await refresh_issue_from_sources(
                db, issue_id, registry=client, gcd_api_enabled=True, cache_first=cached
            )
            await db.commit()

    await refresh_api(False)
    checked, hit = await client.read_cache.peek_issue(source, 1, "9000")
    assert checked and hit.indexed_contents == adapter.data.indexed_contents
    assert "Inside the story" not in hit.model_dump_json()
    await refresh_api(True)
    assert adapter.calls == [("issue", "9000")]
    adapter.data = api_profile([{**api_story(), "title": "Incomplete"}])
    await refresh_api(False)
    rows = await records(factory)
    assert len([r for r in rows if r.source == "gcd_local"]) == 3
    api = [r for r in rows if r.source == source.value]
    assert [(c.external_id, c.content_kind) for c in api] == [
        ("102", "supplement"),
        ("101", "story"),
    ]
    story = api[1]
    assert (story.title, story.page_count_thousandths, story.cast_text, story.synopsis) == (
        "An interlude",
        2125,
        "Hero [Alex]; Visitor",
        "Inside the story",
    )
    async with factory() as db:
        credits = (
            await db.scalars(
                select(ContentCredit)
                .where(ContentCredit.content_id == story.id)
                .order_by(ContentCredit.position)
            )
        ).all()
        assert [(c.role, c.literal_text, c.creator_external_id) for c in credits] == [
            ("script", "Pat", None),
            ("script", "Jo (as J.)", None),
            ("pencils", "Kim", None),
        ]
        assert not await db.scalar(
            select(ContentAppearance).where(ContentAppearance.content_id == story.id)
        )
        assert (
            len(
                (
                    await db.scalars(
                        select(ContentLabel).where(
                            ContentLabel.content_id == story.id, ContentLabel.kind == "genres"
                        )
                    )
                ).all()
            )
            == 2
        )


@pytest.mark.parametrize("has_issue_title,disputed", [(True, False), (False, False), (True, True)])
async def test_explicit_fetch_indexes_both_gcd_sources_but_opening_does_not(
    identity_probe_db, tmp_path, monkeypatch, has_issue_title, disputed
):
    from pydantic import SecretStr

    from pullbox.models import IssueCoverListing, IssueEdition
    from pullbox.services import issue_editor_sources
    from pullbox.services.metadata_read_cache import MetadataReadCache
    from pullbox.services.metadata_sources import SourceRuntime
    from tests.integration.metadata_identity.test_issue_refresh import IssueAdapter

    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = catalog(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_issue SET variant_of_id=9000 WHERE id=13")
        if not has_issue_title:
            db.execute("UPDATE gcd_issue SET title='' WHERE id=9000")
            db.execute("UPDATE gcd_story SET title_inferred=0 WHERE id=101")
    local, api = Source.GCD_LOCAL, Source.GCD_API_V2
    story = {**api_story(), "title": "Interlude"} if disputed else api_story()
    adapter = IssueAdapter(api_profile([story]))
    cache = MetadataReadCache(factory)
    snapshot = await validate_candidate(str(path))

    async def runtimes(*args, **kwargs):
        return [
            SourceRuntime(runtime(local, revision=1).policy, gcd_snapshot=snapshot),
            SourceRuntime(runtime(api, revision=1).policy, SecretStr("test-token")),
        ]

    def registry_for_editor(*args, **kwargs):
        kwargs["read_cache"] = cache
        return MetadataSourceRegistry(
            *args,
            factories={
                local: registration(GcdLocalSource(snapshot), capabilities=list(SourceCapability)),
                api: registration(adapter, capabilities=[SourceCapability.ISSUE_DETAILS]),
            },
            **kwargs,
        )

    monkeypatch.setattr(issue_editor_sources, "load_source_runtime", runtimes)
    monkeypatch.setattr(issue_editor_sources, "MetadataSourceRegistry", registry_for_editor)

    async def compare(remote):
        async with factory() as db:
            result = await issue_editor_sources.compare_issue_sources(
                db, issue_id, remote=remote, gcd_api_enabled=True
            )
            await db.commit()
            return result

    local_row = next(row for row in (await compare(False)).sources if row.source == local)
    if has_issue_title:
        assert local_row.values["title"] == "First" and "title" not in local_row.field_labels
    else:
        assert local_row.values["title"] == "Interlude"
        assert local_row.field_labels["title"] == "GCD Local (story title)"
    assert not await records(factory) and not adapter.calls
    for _ in range(2):
        result = await compare(True)
        assert [row.source for row in result.sources] == [api]
        if disputed:
            assert "title" not in result.sources[0].values
            assert "title" not in result.sources[0].field_labels
        else:
            assert result.sources[0].values["title"] == "An interlude"
            assert result.sources[0].field_labels["title"].endswith("(story title)")
        assert "Inside the story" not in result.model_dump_json()
        assert sorted((r.source, r.external_id) for r in await records(factory)) == [
            (api.value, "101"),
            (local.value, "101"),
            (local.value, "102"),
            (local.value, "103"),
        ]
        async with factory() as db:
            assert (await db.scalars(select(IssueCoverListing.external_id))).all() == ["13"]
            assert not await db.scalar(select(IssueEdition.id))
    monkeypatch.setattr(cache, "peek_issue", AsyncMock(return_value=None))
    retained = next(row for row in (await compare(False)).sources if row.source == api)
    assert retained.values.get("title") == (None if disputed else "An interlude")
    assert adapter.calls == [("issue", "9000")]


@pytest.mark.parametrize("parent", ["2999", "9999"])
async def test_refresh_collects_verified_cache_without_requesting_lower_priority_source(
    identity_probe_db, monkeypatch, parent
):
    from pydantic import SecretStr

    from pullbox.services import metadata_issue_refresh
    from pullbox.services.metadata_read_cache import MetadataReadCache
    from pullbox.services.metadata_sources import SourceRuntime
    from tests.integration.metadata_identity.test_issue_refresh import IssueAdapter, reader

    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    source = Source.GCD_API_V2
    profile = api_profile([api_story()])
    profile.series_external_id = parent
    adapter = IssueAdapter(profile)
    client = reader(adapter, gcd_api_enabled=True)
    client.runtime[source] = SourceRuntime(
        runtime(source, revision=1).policy, SecretStr("test-token")
    )
    client.read_cache = MetadataReadCache(factory)
    assert (await client.issue(source, "9000")).data
    # Leave only appearance gaps the API can't supply. Its index is not a field winner.
    async with factory.begin() as db:
        (await db.get(Issue, issue_id)).content_rating = "Teen"
    from pullbox.core.featured_names import APPEARANCE_GROUP

    monkeypatch.setattr(
        metadata_issue_refresh, "ISSUE_REFRESH", frozenset({"content_rating", *APPEARANCE_GROUP})
    )
    async with factory() as db:
        await refresh_issue_from_sources(db, issue_id, registry=client, gcd_api_enabled=True)
        await db.commit()
    assert adapter.calls == [("issue", "9000")]
    assert [r.external_id for r in await records(factory)] == (["101"] if parent == "2999" else [])


async def test_issue_contents_only_on_verified_single_issue_refresh(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = catalog(tmp_path / "gcd.db")
    async with factory() as session:
        original_ids = (await session.scalars(select(Issue.id).order_by(Issue.id))).all()
    read = await (await registry(path)).issue(Source.GCD_LOCAL, "9000")
    assert read.data is not None and read.data.indexed_contents is None
    await refresh(factory, issue_id, path, commit=False)
    assert not await records(factory)
    await refresh(factory, issue_id, path)
    rows = await records(factory)
    assert [(c.external_id, c.content_type, c.title) for c in rows] == [
        ("102", "cover", None),
        ("101", "comic story", "Interlude"),
        ("103", "illustration", "Interlude"),
    ]
    assert all(
        (c.issue_id, c.source, c.issue_external_id, c.series_external_id)
        == (issue_id, "gcd_local", "9000", "2999")
        for c in rows
    )
    story = rows[1]
    assert (
        story.page_count_thousandths == 2125 and story.page_count_uncertain and story.title_inferred
    )
    assert (story.feature, story.synopsis, story.first_line, story.job_number, story.notes) == (
        "Hero",
        "Story summary",
        "First",
        "001",
        "Note",
    )
    assert rows[2].page_count_thousandths is None and not rows[2].title_inferred
    async with factory() as session:
        assert (await session.scalars(select(Issue.id).order_by(Issue.id))).all() == original_ids
        assert (await session.get(Issue, issue_id)).description != "Story summary"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "UPDATE gcd_story SET title='Corrected',synopsis='',sequence_number=4 WHERE id=101"
        )
    await refresh(factory, issue_id, path)
    updated = await records(factory)
    assert len(updated) == 3 and updated[-1].id == story.id
    assert updated[-1].title == "Corrected" and updated[-1].synopsis == "Story summary"


@pytest.mark.parametrize(
    "mutation",
    [
        "DELETE FROM gcd_story WHERE id=101",
        "DELETE FROM gcd_story_type WHERE id=19",
        "UPDATE gcd_story SET page_count=1.2345 WHERE id=101",
        "UPDATE gcd_story SET title=printf('%-256s','Misleading') || 'tail' WHERE id=101",
        "UPDATE gcd_story SET title='Prefix' || char(0) || 'tail' WHERE id=101",
        "UPDATE gcd_story SET title_inferred=2 WHERE id=101",
        "UPDATE gcd_story SET sequence_number=1 WHERE id=103",
        "DROP TABLE gcd_story_type",
        """WITH RECURSIVE n(x) AS (VALUES(4) UNION ALL SELECT x+1 FROM n WHERE x<=260)
        INSERT INTO gcd_story(id,issue_id,sequence_number,type_id,
                              title_inferred,page_count_uncertain)
        SELECT x+1000,9000,x,19,0,0 FROM n""",
    ],
)
async def test_incomplete_or_ambiguous_index_never_replaces_saved_contents(
    identity_probe_db, tmp_path, mutation
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = catalog(tmp_path / "gcd.db")
    await refresh(factory, issue_id, path)
    before = await records(factory)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_story SET title='Partial' WHERE id=102")
        db.execute(mutation)
    await refresh(factory, issue_id, path)
    assert [(c.id, c.title) for c in await records(factory)] == [(c.id, c.title) for c in before]


async def test_wrong_parent_cannot_write_any_contents(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = catalog(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_issue SET series_id=3001 WHERE id=9000")
    with pytest.raises(ValueError, match="parent"):
        await refresh(factory, issue_id, path)
    assert not await records(factory)
