"""The issue's printed publisher and logos must never replace series or XML values."""

from datetime import date
from uuid import uuid4
from zipfile import ZipFile

import pytest
from sqlalchemy import text

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue
from pullbox.providers.metadata import gcd_api_normalization
from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
from pullbox.services import issue_editor_sources
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.services.issue_metadata_editor import IssueMetadataEditError, custom_issue_value
from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_issue_refresh import (
    IssueAdapter,
    reader,
    seed_gcd_link,
)
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.unit.test_metadata_discovery import runtime

ROW = {
    "id": 9000,
    "series": {"id": 2999},
    "number": "1",
    "indicia_publisher": {"id": 16, "name": "Marvel Publishing Inc."},
    "indicia_frequency": "monthly",
    "keywords": ["Signed", "New York, NY"],
    "notes": "On-sale date from DC Releases #28.",
    "brand_emblems": [
        {"id": 5218, "name": "Marvel [in horizontal box]"},
        {"id": 2, "name": "B, Inc."},
    ],
}


@pytest.mark.parametrize("value", ["A\na", "A\n\nB", "A\tB", "A" * 256])
def test_no_lossy_labels(value):
    with pytest.raises(IssueMetadataEditError, match="keywords"):
        custom_issue_value("keywords", value)
    with pytest.raises(IssueMetadataEditError):
        custom_issue_value("cover_brands", value)
    with pytest.raises(IssueMetadataEditError):
        custom_issue_value("indicia_publisher", value)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "one; two",
        [],
        ["A", "a"],
        ["A", ""],
        ["A", 1],
        ["a\nb"],
        ["A" * 256],
        [str(i) for i in range(129)],
    ],
)
def test_incomplete_gcd_keywords_do_not_fall_back_to_stories_or_tags(raw):
    profile = gcd_api_normalization.issue_detail(
        {**ROW, "keywords": raw, "stories": [{"keywords": ["Story keyword"]}]}
    )
    assert "keywords" not in issue_editor_sources._values(profile)
    assert "keywords" not in issue_editor_sources._values(gcd_api_normalization.issue(ROW))


def test_bad_brand_reference_never_offers_half_a_list():
    profile = gcd_api_normalization.issue_detail(
        {**ROW, "brand_emblems": [ROW["brand_emblems"][0], {"id": 2}]}
    )
    choices = issue_editor_sources._values(profile)
    assert "cover_brands" not in choices
    assert choices["indicia_publisher"] == "Marvel Publishing Inc."
    assert "indicia_publisher" not in issue_editor_sources._values(gcd_api_normalization.issue(ROW))


@pytest.mark.parametrize("source", [MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2])
async def test_cast_names_require_exact_link_and_explicit_choice(
    identity_probe_db, monkeypatch, source
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    profile = gcd_api_normalization.issue_detail(
        {
            **ROW,
            "stories": [
                {"type": {"id": 19, "name": "comic story"}, "characters": "Wolverine; Skaar"},
                {"type": {"id": 21, "name": "text story"}, "characters": "Guest"},
                {"characters": "Unclassified"},
            ],
        }
    ).model_copy(update={"source": source})
    original = await read(factory, issue_id)
    assert not original.values["main_character_or_team"]

    async def runtimes(*args, **kwargs):
        return [runtime(source, revision=1)]

    async def detail(self, requested, external_id):
        return MetadataFetch(status=SourceStatus.OK, data=profile)

    async def compare():
        async with factory() as session:
            result = await issue_editor_sources.compare_issue_sources(
                session, issue_id, remote=source == MetadataSource.GCD_API_V2, gcd_api_enabled=True
            )
            return result.sources[0]

    with monkeypatch.context() as patch:
        patch.setattr(issue_editor_sources, "load_source_runtime", runtimes)
        patch.setattr(issue_editor_sources.MetadataSourceRegistry, "issue", detail)
        row = await compare()
        assert [c.value for c in row.featured_choices] == ["Wolverine", "Skaar"]
        assert "main_character_or_team" not in row.values
        profile.series_external_id = "3000"
        assert not (await compare()).featured_choices
        profile.series_external_id = "2999"
    async with factory() as session:
        await refresh_issue_from_sources(
            session,
            issue_id,
            gcd_api_enabled=True,
            registry=reader(IssueAdapter(profile), gcd_api_enabled=True),
        )
        await session.commit()
    current = await read(factory, issue_id)
    assert current.values["keywords"] == "Signed\nNew York, NY"
    assert current.source_labels["keywords"] == row.label
    assert "keywords" not in current.protected_fields
    assert not current.values["main_character_or_team"]
    choice = row.featured_choices[1]
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue_id,
            review(
                current,
                main_character_or_team=dict(
                    source="custom",
                    value=choice.value,
                    selection=choice.selection,
                    protect=False,
                ),
            ),
        )
    saved = await read(factory, issue_id)
    assert saved.source_labels["main_character_or_team"] == row.label
    assert saved.values["main_character_or_team"] == "Skaar"


@pytest.mark.parametrize("source", [MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2])
async def test_verified_fields_survive_refresh_and_clear_independently(
    identity_probe_db, monkeypatch, source
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    profile = gcd_api_normalization.issue_detail(ROW).model_copy(update={"source": source})

    async def runtimes(*args, **kwargs):
        return [runtime(source, revision=1)]

    async def detail(self, requested, external_id):
        assert requested == source and external_id == profile.external_id
        return MetadataFetch(status=SourceStatus.OK, data=profile)

    original = await read(factory, issue_id)
    with monkeypatch.context() as patch:
        patch.setattr(issue_editor_sources, "load_source_runtime", runtimes)
        patch.setattr(issue_editor_sources.MetadataSourceRegistry, "issue", detail)
        async with factory() as session:
            comparison = await issue_editor_sources.compare_issue_sources(
                session, issue_id, remote=source == MetadataSource.GCD_API_V2, gcd_api_enabled=True
            )
    row = comparison.sources[0]
    assert "description" not in row.values
    assert "description_kind" not in row.values
    assert "legacy_number" not in row.values and "foc_date" not in row.values
    choices = {
        "notes": ROW["notes"],
        "indicia_publisher": "Marvel Publishing Inc.",
        "publication_frequency": "Monthly",
        "cover_brands": "Marvel [in horizontal box]\nB, Inc.",
        "keywords": "Signed\nNew York, NY",
    }
    edits = {}
    for key, label in choices.items():
        assert row.values[key] == label
        edits[key] = dict(
            source="custom",
            protect=True,
            value=label,
            selection={"source": source.value, "proof": row.proofs[key]},
        )
    async with factory.begin() as session:
        await save_issue_library(session, issue_id, review(original, **edits))
    async with factory() as session:
        await refresh_issue_from_sources(
            session,
            issue_id,
            gcd_api_enabled=True,
            registry=reader(IssueAdapter(profile), gcd_api_enabled=True),
        )
        await session.commit()
    result = await read(factory, issue_id)
    for key, label in choices.items():
        assert result.source_labels[key] == row.label
        assert key in result.protected_fields and result.values[key] == label
    query = text("SELECT name FROM issue_cover_brands WHERE issue_id=:id ORDER BY position")
    async with factory.begin() as session:
        issue = await session.get(Issue, issue_id)
        assert issue.notes == choices["notes"]
        assert result.values["description"] == original.values["description"]
        assert issue.indicia_publisher == choices["indicia_publisher"]
        labels = text(
            "SELECT n.name FROM issue_labels l JOIN issue_label_names n "
            "ON n.id=l.label_id WHERE issue_id=:id AND kind='keywords' ORDER BY position"
        )
        assert (await session.scalars(labels, {"id": issue_id})).all() == ROW["keywords"]
        assert result.values["tags"] == original.values["tags"]
        assert (await session.scalars(query, {"id": issue_id})).all() == choices[
            "cover_brands"
        ].splitlines()
        await save_issue_library(
            session,
            issue_id,
            review(
                result,
                cover_brands=dict(source="clear", protect=True),
                keywords=dict(source="clear", protect=True),
                notes=dict(source="clear", protect=True),
            ),
        )
    after = await read(factory, issue_id)
    async with factory() as session:
        await refresh_issue_from_sources(
            session,
            issue_id,
            gcd_api_enabled=True,
            registry=reader(IssueAdapter(profile), gcd_api_enabled=True),
        )
        await session.commit()
    refreshed = await read(factory, issue_id)
    assert not refreshed.values["keywords"] and "keywords" in refreshed.protected_fields
    assert not after.values["notes"] and "notes" in after.protected_fields
    assert not after.values["keywords"] and "keywords" in after.protected_fields
    async with factory() as session:
        assert not (await session.scalars(labels, {"id": issue_id})).all()
        assert (await session.get(Issue, issue_id)).notes is None
    assert after.values["indicia_publisher"] == choices["indicia_publisher"]
    assert after.values["cover_brands"] == "" and "cover_brands" in after.protected_fields
    async with factory() as session:
        assert not (await session.scalars(query, {"id": issue_id})).all()


async def test_metron_issue_imprint_keeps_its_saved_source(identity_probe_db):
    from pullbox.core.metadata_identity import MetadataEntityKind
    from pullbox.models import Publisher, Series
    from pullbox.services.metadata_editor_origins import choice_proof
    from tests.integration.metadata_identity.test_series_refresh import seed

    _, factory, _ = identity_probe_db
    series_id, issue_id, bundle = await seed(factory)
    async with factory.begin() as session:
        series = await session.get(Series, series_id)
        publisher = Publisher(name="Example Press")
        session.add(publisher)
        await session.flush()
        series.publisher_id = publisher.id
    profile = bundle.issues[0]
    source = MetadataSource.METRON_API
    proof = choice_proof(
        MetadataEntityKind.ISSUE,
        issue_id,
        "imprint",
        "Night Line",
        source,
        profile.external_id,
        profile.series_external_id,
    )
    original = await read(factory, issue_id)
    choice = dict(
        source="custom",
        value="Night Line",
        protect=True,
        selection={"source": source, "proof": proof},
    )
    async with factory.begin() as session:
        await save_issue_library(session, issue_id, review(original, imprint=choice))
    saved = await read(factory, issue_id)
    assert saved.source_labels["imprint"] == "Metron"
    assert "imprint" in saved.protected_fields
    async with factory.begin() as session:
        await save_issue_library(
            session, issue_id, review(saved, imprint=dict(source="reset", protect=False))
        )
    unlocked = await read(factory, issue_id)
    assert unlocked.source_labels["imprint"] == "Metron"
    assert unlocked.values["imprint"] == "Night Line"


@pytest.mark.parametrize(
    "field, raw, hint",
    [
        ("alternative_number", value, "alternative issue number")
        for value in (" 1", "1\n2", "A" * 256)
    ]
    + [
        ("foc_date", value, "cutoff")
        for value in ("2025-02-29", "2026-04", "20260302", "0", "2026-03-02T00:00:00")
    ],
)
def test_alternative_number_and_cutoff_validation(field, raw, hint):
    with pytest.raises(IssueMetadataEditError, match=hint):
        custom_issue_value(field, raw)


@pytest.mark.parametrize("raw", ["advertising", "Synopsis", "solicitation ", ""])
def test_summary_type_rejects_unsupported_labels(raw):
    with pytest.raises(IssueMetadataEditError, match="summary type"):
        custom_issue_value("description_kind", raw)


async def test_summary_type_is_an_independent_protected_library_choice(identity_probe_db):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    before = await read(factory, issue_id)
    assert before.values["description_kind"] == ""
    async with factory.begin() as session:
        saved = await save_issue_library(
            session,
            issue_id,
            review(before, description_kind=dict(source="custom", value="synopsis", protect=True)),
        )
    assert saved.values["description"] == before.values["description"]
    assert saved.source_labels["description_kind"] == "Custom"
    assert "description_kind" in saved.protected_fields
    async with factory() as session:
        await refresh_issue_from_sources(
            session,
            issue_id,
            gcd_api_enabled=True,
            registry=reader(
                IssueAdapter(gcd_api_normalization.issue_detail(ROW)), gcd_api_enabled=True
            ),
        )
        await session.commit()
    current = await read(factory, issue_id)
    assert current.values["description_kind"] == "synopsis"
    async with factory.begin() as session:
        issue = await session.get(Issue, issue_id)
        assert issue.description_kind == "synopsis"
        cleared = await save_issue_library(
            session, issue_id, review(current, description_kind=dict(source="clear", protect=True))
        )
    assert not cleared.values["description_kind"]
    assert "description_kind" in cleared.protected_fields
    assert cleared.values["description"] == current.values["description"]


async def test_alternative_number_and_cutoff_are_independent_library_facts(identity_probe_db):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    async with factory.begin() as session:
        old = await read_issue_library(session, issue_id)
        issue = await session.get(Issue, issue_id)
        identity = issue.issue_number, issue.issue_number_text, issue.status
        saved = await save_issue_library(
            session,
            issue_id,
            review(
                old,
                alternative_number=dict(source="custom", value="007-B", protect=True),
                foc_date=dict(source="custom", value="2024-02-29", protect=False),
            ),
        )
    assert (
        saved.values["alternative_number"] == "007-B" and saved.values["foc_date"] == "2024-02-29"
    )
    assert saved.source_labels["alternative_number"] == saved.source_labels["foc_date"] == "Custom"
    assert (
        "alternative_number" in saved.protected_fields and "foc_date" not in saved.protected_fields
    )
    async with factory.begin() as session:
        issue = await session.get(Issue, issue_id)
        assert issue.alternative_number == "007-B" and issue.foc_date == date(2024, 2, 29)
        assert (issue.issue_number, issue.issue_number_text, issue.status) == identity
        other = old.values.keys() - {"alternative_number", "foc_date"}
        assert {k: saved.values[k] for k in other} == {k: old.values[k] for k in other}
        await save_issue_library(
            session, issue_id, review(saved, foc_date=dict(source="clear", protect=True))
        )
    with pytest.raises(ValueError, match="changed"):
        async with factory.begin() as session:
            await save_issue_library(
                session,
                issue_id,
                review(saved, alternative_number=dict(source="clear", protect=True)),
            )
    async with factory() as session:
        await refresh_issue_from_sources(
            session,
            issue_id,
            gcd_api_enabled=True,
            registry=reader(
                IssueAdapter(gcd_api_normalization.issue_detail(ROW)), gcd_api_enabled=True
            ),
        )
        await session.commit()
    current = await read(factory, issue_id)
    assert current.values["alternative_number"] == "007-B"
    assert not current.values["foc_date"]
    assert {"alternative_number", "foc_date"} <= set(current.protected_fields)


async def test_mixed_xml_write_keeps_issue_publication_details_in_library(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        original = await read(factory, issue_id)
        edits = {
            "title": "New title",
            "indicia_publisher": "Printed Corp.",
            "publication_frequency": "Quarterly except October",
            "cover_brands": "Logo A\nLogo B",
            "keywords": "Library keyword\nNew York, NY",
            "alternative_number": "007-B",
            "foc_date": "2024-02-29",
            "description_kind": "solicitation",
        }
        draft = review(
            original,
            **{
                key: dict(source="custom", value=value, protect=True)
                for key, value in edits.items()
            },
        )
        async with factory() as session:
            preview = (await prepare_file_metadata(session, issue_id, editor=draft)).preview
        assert preview.ready
        await write_file_metadata(
            factory,
            issue_id,
            preview.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=draft,
        )
        result = await read(factory, issue_id)
        assert edits.items() <= result.values.items()
        with ZipFile(path) as archive:
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                data = archive.read(name)
                assert b"Quarterly except October" not in data
                assert b"Library keyword" not in data
                assert (b"007-B" in data) == (
                    name == "MetronInfo.xml"
                ) and b"2024-02-29" not in data
                assert b"solicitation" not in data
                assert (
                    b"New title" in data and b"Printed Corp." not in data and b"Logo A" not in data
                )
