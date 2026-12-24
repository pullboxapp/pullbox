"""Alternate numbering is descriptive, not an issue identity or a catalog count."""

import pytest
from sqlalchemy import select

from pullbox.models import Issue
from pullbox.providers.metadata import metron_normalization
from pullbox.schemas.issue_metadata_editor import IssueNumberResolution
from pullbox.services.issue_editor_sources import _values
from pullbox.services.issue_library_editor import save_issue_library
from pullbox.services.issue_metadata_editor import IssueMetadataEditError
from pullbox.services.issue_number_consolidation import backfill
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_comicinfo_text_editor import documents
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import edit
from tests.integration.metadata_identity.test_issue_tag_editor import preview, source
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)


async def _old_numbers(factory, current, legacy, *, protect=False, legacy_lock=True):
    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.models.metadata_baseline import IssueMetadataBaseline
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot
    from tests.integration.metadata_identity.test_series_refresh import seed

    _, issue_id, bundle = await seed(factory)
    initial = await read(factory, issue_id)
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue_id,
            review(
                initial,
                alternative_number=dict(source="custom", value=current, protect=protect)
                if current
                else dict(source="clear", protect=protect),
                alternate_number=dict(source="custom", value="005-C", protect=False),
            ),
        )
        row = await session.scalar(select(IssueMetadataBaseline).filter_by(issue_id=issue_id))
        issue = await session.get(Issue, issue_id)
        issue.legacy_number = legacy
        old = MetadataSnapshot.model_validate_json(row.snapshot_json)
        origin = next(o for o in old.origins if o.field == "alternative_number")
        older = origin.model_copy(
            update={
                "field": "legacy_number",
                "user_override": legacy_lock,
                "provider_managed": not legacy_lock,
            }
        )
        origins = {o.field: o for o in old.origins}
        if current and current == legacy:
            origins["alternative_number"] = origin.model_copy(
                update={"source": MetadataSource.METRON_API, "provider_managed": False}
            )
        old = old.model_copy(
            update={
                "values": old.values.model_copy(update={"legacy_number": legacy}),
                "origins": (*origins.values(), older),
            }
        )
        row.snapshot_json = old.model_dump_json()
    return issue_id, bundle.issues[0]


@pytest.mark.parametrize(
    "current,legacy,locked",
    [(None, "007-B", False), (None, "007-B", True), ("007-B", "007-B", True), (None, None, True)],
)
async def test_consolidation_keeps_the_exact_label_and_stronger_lock(
    identity_probe_db, current, legacy, locked
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await _old_numbers(factory, current, legacy, legacy_lock=locked)
    before = await read(factory, issue_id)
    assert "legacy_number" not in before.values
    assert before.values["alternative_number"] == (legacy or "")

    assert await backfill(factory) == 1
    saved = await read(factory, issue_id)
    assert saved.values["alternative_number"] == (legacy or "")
    assert ("alternative_number" in saved.protected_fields) == locked
    if current:
        assert saved.source_labels["alternative_number"] == "Metron"
    assert saved.values["alternate_number"] == "005-C"
    assert saved.number_conflict is None
    assert await backfill(factory) == 0
    assert (await read(factory, issue_id)).revision == saved.revision
    async with factory() as session:
        issue = await session.get(Issue, issue_id)
        assert issue.legacy_number is None and issue.alternative_number == legacy


@pytest.mark.parametrize(
    "current,legacy,keep",
    [("688", "0688", "legacy"), (None, "007-B", "alternative"), ("0150-X", None, "legacy")],
)
async def test_conflict_needs_a_current_explicit_choice(identity_probe_db, current, legacy, keep):
    _, factory, _ = identity_probe_db
    issue_id, _ = await _old_numbers(factory, current, legacy, protect=True)
    before = await read(factory, issue_id)
    assert before.number_conflict.legacy == legacy

    assert await backfill(factory) == 0
    with pytest.raises(ValueError, match="number"):
        async with factory.begin() as session:
            await save_issue_library(
                session,
                issue_id,
                review(
                    before, alternative_number=dict(source="custom", value="999", protect=False)
                ),
            )
    resolution = IssueNumberResolution(library_revision=before.revision, number_choice=keep)
    async with factory.begin() as session:
        saved = await save_issue_library(session, issue_id, resolution)
    assert saved.number_conflict is None
    assert saved.values["alternative_number"] == ((legacy if keep == "legacy" else current) or "")
    assert saved.values["alternate_number"] == "005-C"
    assert "alternative_number" in saved.protected_fields
    with pytest.raises(ValueError, match="changed"):
        async with factory.begin() as session:
            await save_issue_library(session, issue_id, resolution)


async def test_refresh_preserves_competing_numbers_and_card_warning(identity_probe_db):
    from pullbox.services.issue_metadata_links import read_issue_links
    from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
    from tests.integration.metadata_identity.test_issue_refresh import IssueAdapter, reader

    _, factory, _ = identity_probe_db
    issue_id, ref = await _old_numbers(factory, "15", "0150-X")
    profile = metron_normalization.issue_detail(
        {
            "id": ref.external_id,
            "series": {"id": ref.series_external_id},
            "number": ref.issue_number_text,
            "alt_number": "333",
        }
    )
    async with factory() as session:
        await refresh_issue_from_sources(
            session, issue_id, gcd_api_enabled=False, registry=reader(IssueAdapter(profile))
        )
        await session.commit()
    async with factory() as session:
        links = await read_issue_links(session, issue_id, gcd_api_enabled=False)
        assert links.number_conflict
        issue = await session.get(Issue, issue_id)
        assert (issue.alternative_number, issue.legacy_number) == ("15", "0150-X")
    saved = await read(factory, issue_id)
    assert saved.number_conflict.legacy_locked and not saved.number_conflict.alternative_locked


async def test_file_sync_waits_for_number_review(identity_probe_db, tmp_path):
    from pullbox.services.archive_metadata_preservation import ArchiveMetadataRenderError
    from pullbox.services.issue_file_metadata import prepare_file_metadata

    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        before = path.read_bytes()
        async with factory.begin() as session:
            issue = await session.get(Issue, issue_id)
            issue.alternative_number = "12"
            issue.legacy_number = "13"
        async with factory() as session:
            with pytest.raises(ArchiveMetadataRenderError, match="issue_number_review"):
                await prepare_file_metadata(session, issue_id, automatic_pair=True)
        assert path.read_bytes() == before


async def test_unsafe_legacy_label_is_retained_not_copied_to_xml(identity_probe_db):
    _, factory, _ = identity_probe_db
    issue_id, _ = await _old_numbers(factory, None, "[cvdb123]")
    assert await backfill(factory) == 0
    saved = await read(factory, issue_id)
    assert not saved.number_conflict.legacy_selectable
    with pytest.raises(ValueError, match="legacy number"):
        async with factory.begin() as session:
            await save_issue_library(
                session,
                issue_id,
                IssueNumberResolution(library_revision=saved.revision, number_choice="legacy"),
            )
    assert (await read(factory, issue_id)).number_conflict.legacy == "[cvdb123]"


async def test_library_alternative_refreshes_until_locked_and_keeps_exact_number(identity_probe_db):
    from pullbox.core.metadata_identity import MetadataEntityKind
    from pullbox.services.metadata_editor_origins import choice_proof
    from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
    from tests.integration.metadata_identity.test_issue_refresh import IssueAdapter, reader
    from tests.integration.metadata_identity.test_series_refresh import seed

    _, factory, _ = identity_probe_db
    series_id, issue_id, bundle = await seed(factory)
    reference = bundle.issues[0]
    row = {
        "id": reference.external_id,
        "series": {"id": reference.series_external_id},
        "number": reference.issue_number_text,
        "alt_number": "0150-X",
    }
    profile = metron_normalization.issue_detail(row)
    assert _values(metron_normalization.issue(row))["alternative_number"] == "0150-X"
    choices = _values(profile)
    assert choices["alternative_number"] == "0150-X" and "alternate_number" not in choices
    async with factory() as session:
        await refresh_issue_from_sources(
            session, issue_id, gcd_api_enabled=False, registry=reader(IssueAdapter(profile))
        )
        await session.commit()
    before = await read(factory, issue_id)
    assert before.values["alternative_number"] == "0150-X"
    assert before.source_labels["alternative_number"] == "Metron"
    assert "alternative_number" not in before.protected_fields
    proof = choice_proof(
        MetadataEntityKind.ISSUE,
        issue_id,
        "alternative_number",
        "0150-X",
        profile.source,
        profile.external_id,
        profile.series_external_id,
    )
    selection = {"source": profile.source, "proof": proof}
    draft = review(
        before,
        alternative_number=dict(source="custom", value="0150-X", protect=True, selection=selection),
    )
    async with factory.begin() as session:
        await save_issue_library(session, issue_id, draft)
    async with factory() as session:
        changed = metron_normalization.issue_detail({**row, "alt_number": "151"})
        await refresh_issue_from_sources(
            session, issue_id, gcd_api_enabled=False, registry=reader(IssueAdapter(changed))
        )
        await session.commit()
    saved = await read(factory, issue_id)
    assert saved.values["alternative_number"] == "0150-X"
    assert saved.source_labels["alternative_number"] == "Metron"
    assert "alternative_number" in saved.protected_fields
    async with factory.begin() as session:
        current = await session.get(Issue, issue_id)
        assert current.alternative_number == "0150-X"
        assert (current.series_id, current.issue_number_text, current.issue_number) == (
            series_id,
            "1",
            1,
        )
        await save_issue_library(
            session, issue_id, review(saved, alternative_number=dict(source="clear", protect=True))
        )
    cleared = await read(factory, issue_id)
    assert not cleared.values["alternative_number"]
    assert "alternative_number" in cleared.protected_fields


async def test_library_crossover_preserves_identity_and_metron_number(identity_probe_db, tmp_path):
    from uuid import uuid4

    from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
    from tests.integration.metadata_identity.test_issue_metadata_editor import (
        no_control,
        no_progress,
    )

    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<AlternateSeries>Event</AlternateSeries>"
            "<AlternateNumber>003-b</AlternateNumber><AlternateCount>+0018</AlternateCount>",
            mi_extra="<AlternativeNumber>0150-X</AlternativeNumber>",
        )
        before = path.read_bytes(), path.stat().st_mtime_ns
        initial = await read(factory, issue)
        fields = ("alternate_series", "alternate_number", "alternate_count")
        assert all(initial.values[key] == "" for key in fields)
        async with factory() as session:
            row = await session.get(Issue, issue)
            identity = (row.series_id, row.issue_number_text, row.issue_number)
            report = (await prepare_file_metadata(session, issue, editor=review(initial))).preview
        edits = {}
        for key in (*fields, "alternative_number"):
            field = next(f for f in report.editor_fields if f.key == "issue." + key)
            choice = next(o for o in field.options if o.source.endswith(".xml"))
            assert choice.proof
            edits[key] = dict(
                source="custom",
                value=choice.value,
                protect=key == "alternate_number",
                selection=dict(source=choice.source, proof=choice.proof),
            )
        async with factory.begin() as session:
            await save_issue_library(session, issue, review(initial, **edits))
        saved = await read(factory, issue)
        assert [saved.values[key] for key in fields] == ["Event", "003-b", "18"]
        assert all(saved.source_labels[key] == "ComicInfo.xml" for key in fields)
        assert saved.source_labels["alternative_number"] == "MetronInfo.xml"
        assert "alternate_number" in saved.protected_fields
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        async with factory() as session:
            row = await session.get(Issue, issue)
            assert (row.alternate_series, row.alternate_number, row.alternate_count) == (
                "Event",
                "003-b",
                18,
            )
        draft = review(
            saved,
            alternate_series=dict(source="custom", value="Second event", protect=False),
            alternate_number=dict(source="custom", value="0004-A", protect=True),
            alternate_count=dict(source="custom", value="0", protect=False),
        )
        async with factory() as session:
            report = (await prepare_file_metadata(session, issue, editor=draft)).preview
        assert report.ready
        await write_file_metadata(
            factory,
            issue,
            report.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=draft,
        )
        ci, mi = documents(path)
        assert [
            ci.findtext(k) for k in ("AlternateSeries", "AlternateNumber", "AlternateCount")
        ] == ["Second event", "0004-A", "0"]
        assert ci.findtext("Number") == mi.findtext("Number") == "50-X"
        assert mi.findtext("AlternativeNumber") == "0150-X"
        updated = await read(factory, issue)
        assert updated.values["alternate_count"] == "0"
        async with factory.begin() as session:
            row = await session.get(Issue, issue)
            assert (row.series_id, row.issue_number_text, row.issue_number) == identity
            assert row.alternative_number == "0150-X" and row.alternate_count == 0
            await save_issue_library(
                session, issue, review(updated, alternate_count=dict(source="clear", protect=True))
            )
        cleared = await read(factory, issue)
        assert (
            cleared.values["alternate_count"] == ""
            and "alternate_count" in cleared.protected_fields
        )
        assert cleared.values["alternate_number"] == "0004-A"
        assert documents(path)[0].findtext("AlternateCount") == "0"


async def test_file_save_only_changes_metron_alternative_number(identity_probe_db, tmp_path):
    from uuid import uuid4

    from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
    from tests.integration.metadata_identity.test_issue_metadata_editor import (
        no_control,
        no_progress,
    )

    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<AlternateNumber>003-b</AlternateNumber>",
            mi_extra="<AlternativeNumber>150</AlternativeNumber>",
        )
        before = path.read_bytes()
        first = review(
            await read(factory, issue),
            alternative_number=dict(source="custom", value="00150", protect=False),
        )
        async with factory.begin() as session:
            await save_issue_library(session, issue, first)
        assert path.read_bytes() == before
        draft = review(
            await read(factory, issue),
            alternative_number=dict(source="custom", value="0150-X", protect=False),
        )
        async with factory() as session:
            report = (await prepare_file_metadata(session, issue, editor=draft)).preview
        assert report.ready
        await write_file_metadata(
            factory,
            issue,
            report.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=draft,
        )
        saved = await read(factory, issue)
        assert "alternative_number" not in saved.protected_fields
        assert saved.values["alternative_number"] == "0150-X"
        ci, mi = documents(path)
        assert ci.findtext("AlternateNumber") == "003-b"
        assert mi.findtext("AlternativeNumber") == "0150-X"
        assert ci.findtext("Number") == mi.findtext("Number") == "50-X"


async def test_alternate_numbers_belong_to_their_own_document(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<AlternateSeries>Crossover</AlternateSeries>"
            "<AlternateNumber>013-A</AlternateNumber><AlternateCount>+0018</AlternateCount>",
            mi_extra="<AlternativeNumber>150</AlternativeNumber>",
        )
        original = path.read_bytes()
        report = await preview(factory, issue)
        assert report.ready
        rows = {r.key: r for r in report.editor_fields}
        for field, doc, value in (
            ("alternate_series", "ComicInfo.xml", "Crossover"),
            ("alternate_number", "ComicInfo.xml", "013-A"),
            ("alternate_count", "ComicInfo.xml", "18"),
            ("alternative_number", "MetronInfo.xml", "150"),
        ):
            assert "issue." + field in rows
            assert {o.source: o.value for o in rows["issue." + field].options} == {
                "library": "",
                doc: value,
            }
        edits = {
            "alternate_series": {"source": "ComicInfo.xml"},
            "alternate_number": {"source": "custom", "value": "003-b"},
            "alternate_count": {"source": "ComicInfo.xml"},
            "alternative_number": {"source": "custom", "value": "0150-X"},
        }
        assert (await preview(factory, issue, edits)).ready and path.read_bytes() == original
        await edit(factory, issue, edits)
        ci, mi = documents(path)
        assert (
            ci.findtext("AlternateNumber") == "003-b"
            and mi.findtext("AlternativeNumber") == "0150-X"
        )
        assert ci.findtext("AlternateCount") == "+0018"
        assert ci.findtext("Number") == mi.findtext("Number") == "50-X"
        assert mi.find("AlternateSeries") is ci.find("AlternativeNumber") is None
        assert mi.findtext("IDS/ID") == "42" and mi.find("Series").get("id") == "12"
        async with factory() as session:
            assert (await session.get(Issue, issue)).alternative_number == "0150-X"
            assert (
                await session.scalar(select(Issue.issue_number_text).where(Issue.id == issue))
                == "50-X"
            )
        assert all(
            not r.differs and r.overridden
            for r in (await preview(factory, issue)).editor_fields
            if r.key.removeprefix("issue.") in edits
        )
        await edit(factory, issue, {"alternate_count": {"source": "clear"}})
        ci, mi = documents(path)
        assert ci.find("AlternateCount") is None and ci.findtext("AlternateSeries") == "Crossover"
        assert (
            ci.findtext("AlternateNumber") == "003-b"
            and mi.findtext("AlternativeNumber") == "0150-X"
        )


async def test_bad_count_does_not_block_other_fields_or_become_a_catalog_count(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(factory, plan, path, "", "", ci_extra="<AlternateCount>many</AlternateCount>")
        result = await preview(factory, issue)
        assert result.ready
        row = next(r for r in result.editor_fields if r.key == "issue.alternate_count")
        assert any(o.source == "ComicInfo.xml" and not o.selectable for o in row.options)
        for field, choice in (
            ("alternate_count", {"source": "ComicInfo.xml"}),
            ("alternate_count", {"source": "custom", "value": "2147483648"}),
            ("alternate_count", {"source": "custom", "value": "-2"}),
            ("alternate_number", {"source": "MetronInfo.xml"}),
            ("alternative_number", {"source": "ComicInfo.xml"}),
            ("alternate_series", {"source": "custom", "value": "Team [cvdb123]"}),
        ):
            with pytest.raises(IssueMetadataEditError):
                await preview(factory, issue, {field: choice})
        await edit(factory, issue, {"alternative_number": {"source": "custom", "value": "-1"}})
        assert documents(path)[0].findtext("AlternateCount") == "many"
        for count in ("-1", "0"):
            await edit(factory, issue, {"alternate_count": {"source": "custom", "value": count}})
            assert documents(path)[0].findtext("AlternateCount") == count
        await source(factory, plan, path, "", "", ci_extra="<AlternateCount>0</AlternateCount>")
        stale = await preview(factory, issue)
        assert not stale.ready
        conflict = next(c for c in stale.conflicts if c.key == "xml.AlternativeNumber")
        assert "MetronInfo.xml" in conflict.note
        await edit(factory, issue, {"alternative_number": {"source": "clear"}})
        assert (await preview(factory, issue)).ready


async def test_annotated_metron_number_is_not_partially_replaced(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            mi_extra="<AlternativeNumber>15<!--old-->0</AlternativeNumber>",
        )
        report = await preview(factory, issue)
        row = next(r for r in report.editor_fields if r.key == "issue.alternative_number")
        assert report.ready and not row.editable
        with pytest.raises(IssueMetadataEditError, match="read-only"):
            await preview(
                factory, issue, {"alternative_number": {"source": "custom", "value": "999"}}
            )
        await edit(factory, issue, {"alternate_number": {"source": "custom", "value": "000.5"}})
        assert documents(path)[1].findtext("AlternativeNumber") == "150"
