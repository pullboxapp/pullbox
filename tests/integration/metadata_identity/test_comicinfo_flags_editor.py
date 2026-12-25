"""Review color and manga flags explicitly; these are not a volume or a reader preference."""

from uuid import uuid4

import pytest

from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.models import Issue, Series
from pullbox.schemas.metadata_sources import ProviderIssueRead
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state, save_issue_library
from pullbox.services.issue_metadata_editor import IssueMetadataEditError
from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_comicinfo_text_editor import documents
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import (
    edit,
    no_control,
    no_progress,
)
from tests.integration.metadata_identity.test_issue_refresh import IssueAdapter, reader
from tests.integration.metadata_identity.test_issue_tag_editor import preview, source
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)


async def write_color(factory, issue, key, value, *, pin=False):
    draft = review(
        await read(factory, issue),
        **{
            key: dict(
                source="custom" if value else "clear",
                value=value,
                protect=pin,
                pin_inherited=pin,
            )
        },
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


async def test_inherited_interior_projects_only_when_pinned_and_keeps_its_source(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        sid = plan.target.binding.metadata.series.local_id
        await source(factory, plan, path, "", "")
        async with factory.begin() as session:
            (await session.get(Series, sid)).color = "color cover; grayscale interiors"
        initial = await read(factory, issue)
        assert initial.inherited_codes["interior_color"] == "grayscale"
        await write_color(factory, issue, "cover_color", "two_color")
        assert documents(path)[0].find("BlackAndWhite") is None
        await write_color(factory, issue, "interior_color", "grayscale", pin=True)
        saved = await read(factory, issue)
        assert saved.values["interior_color"] == "grayscale"
        assert saved.source_labels["interior_color"] == "Series"
        assert "interior_color" in saved.protected_fields
        assert documents(path)[0].findtext("BlackAndWhite") == "Yes"
        async with factory() as session:
            member = (await issue_editor_state(session, issue)).issues[0]
            origins = {o.field: o for o in member.baseline.origins}
            assert origins["black_and_white"].pinned_from == "series"


async def test_issue_colors_persist_and_project_only_the_interior(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(factory, plan, path, "", "")
        before = path.read_bytes(), path.stat().st_mtime_ns
        initial = await read(factory, issue)
        async with factory.begin() as session:
            saved = await save_issue_library(
                session,
                issue,
                review(
                    initial,
                    cover_color=dict(source="custom", value="full_color", protect=False),
                    interior_color=dict(source="custom", value="two_color", protect=True),
                ),
            )
        assert saved.values["cover_color"] == "full_color"
        assert saved.values["interior_color"] == "two_color"
        assert saved.values["black_and_white"] == "No"
        assert "interior_color" in saved.protected_fields
        assert "black_and_white" in saved.protected_fields
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        pending = await preview(factory, issue)
        assert any(row.key == "xml.BlackAndWhite" for row in pending.conflicts)
        await write_color(factory, issue, "interior_color", "two_color")
        await edit(factory, issue, {"manga": {"source": "custom", "value": "Yes"}})
        assert (await read(factory, issue)).values["interior_color"] == "two_color"
        assert documents(path)[0].findtext("BlackAndWhite") == "No"
        await write_color(factory, issue, "interior_color", "black_and_white")
        ci, mi = documents(path)
        assert ci.findtext("BlackAndWhite") == "Yes"
        assert mi.find("BlackAndWhite") is None
        assert (await read(factory, issue)).values["cover_color"] == "full_color"
        await write_color(factory, issue, "cover_color", "mixed")
        assert documents(path)[0].findtext("BlackAndWhite") == "Yes"
        await write_color(factory, issue, "interior_color", None)
        assert documents(path)[0].find("BlackAndWhite") is None
        saved = await read(factory, issue)
        assert saved.values["interior_color"] == ""
        assert saved.values["cover_color"] == "mixed"


async def test_legacy_comicinfo_no_is_not_full_color(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(factory, plan, path, "", "", ci_extra="<BlackAndWhite>No</BlackAndWhite>")
        await edit(factory, issue, {"black_and_white": {"source": "ComicInfo.xml"}})
        saved = await read(factory, issue)
        assert saved.values["interior_color"] == "not_black_and_white"
        assert saved.values["cover_color"] == ""
        assert "interior_color" in saved.protected_fields
        assert saved.source_labels["interior_color"] == "ComicInfo.xml"
        async with factory.begin() as session:
            saved = await save_issue_library(
                session,
                issue,
                review(
                    saved,
                    interior_color=dict(source="library", protect=False),
                ),
            )
        assert not {"interior_color", "black_and_white"}.intersection(saved.protected_fields)
        assert saved.values["black_and_white"] == "No"
        assert saved.source_labels["interior_color"] == "ComicInfo.xml"


@pytest.mark.parametrize("legacy", [True, False])
async def test_color_file_selection_preserves_source_and_unlock(
    identity_probe_db, tmp_path, legacy
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(factory, plan, path, "", "", ci_extra="<BlackAndWhite>No</BlackAndWhite>")
        initial = await read(factory, issue)
        async with factory() as session:
            report = (await prepare_file_metadata(session, issue, editor=review(initial))).preview
        row = next(f for f in report.editor_fields if f.key == "issue.black_and_white")
        choice = next(o for o in row.options if o.source == "ComicInfo.xml")

        def select_color(value):
            return review(
                initial,
                interior_color=dict(
                    source="custom",
                    value=value,
                    protect=True,
                    selection=dict(source=choice.source, proof=choice.proof),
                ),
            )

        with pytest.raises(IssueMetadataEditError, match="does not specify"):
            async with factory.begin() as session:
                await save_issue_library(session, issue, select_color("full_color"))
        if legacy:
            await edit(factory, issue, {"black_and_white": {"source": "ComicInfo.xml"}})
            saved = await read(factory, issue)
        else:
            async with factory.begin() as session:
                saved = await save_issue_library(
                    session, issue, select_color("not_black_and_white")
                )
        assert saved.source_labels["interior_color"] == "ComicInfo.xml"
        release = review(saved, interior_color=dict(source="reset", protect=False))
        async with factory() as session:
            report = (await prepare_file_metadata(session, issue, editor=release)).preview
        assert report.ready
        await write_file_metadata(
            factory,
            issue,
            report.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=release,
        )
        after = await read(factory, issue)
        assert after.values["interior_color"] == "not_black_and_white"
        assert not {"black_and_white", "interior_color"}.intersection(after.protected_fields)
        assert documents(path)[0].findtext("BlackAndWhite") == "No"


async def test_library_flags_distinguish_blank_unknown_and_reading_direction(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<Manga>YesAndRightToLeft</Manga><BlackAndWhite>No</BlackAndWhite>",
            mi_extra="<MangaVolume>007</MangaVolume>",
        )
        before = path.read_bytes(), path.stat().st_mtime_ns
        initial = await read(factory, issue)
        assert initial.values["black_and_white"] == initial.values["manga"] == ""
        async with factory() as session:
            report = (await prepare_file_metadata(session, issue, editor=review(initial))).preview
        field = next(f for f in report.editor_fields if f.key == "issue.manga")
        choice = next(o for o in field.options if o.source == "ComicInfo.xml")
        assert choice.value == "YesAndRightToLeft" and choice.proof
        draft = review(
            initial,
            manga=dict(
                source="custom",
                value=choice.value,
                protect=True,
                selection=dict(source=choice.source, proof=choice.proof),
            ),
            black_and_white=dict(source="custom", value="Unknown", protect=False),
        )
        async with factory.begin() as session:
            await save_issue_library(session, issue, draft)
        saved = await read(factory, issue)
        assert saved.source_labels["manga"] == "ComicInfo.xml"
        assert "manga" in saved.protected_fields
        assert saved.values["manga_volume"] == initial.values["manga_volume"]
        async with factory() as session:
            row = await session.get(Issue, issue)
            assert (row.black_and_white, row.manga) == ("Unknown", choice.value)
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        change = review(
            saved,
            manga=dict(source="clear", protect=True),
            black_and_white=dict(source="custom", value="Yes", protect=False),
        )
        async with factory() as session:
            report = (await prepare_file_metadata(session, issue, editor=change)).preview
        assert report.ready
        await write_file_metadata(
            factory,
            issue,
            report.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=change,
        )
        after = await read(factory, issue)
        assert after.values["manga"] == "" and "manga" in after.protected_fields
        ci, mi = documents(path)
        assert ci.find("Manga") is None and ci.findtext("BlackAndWhite") == "Yes"
        assert mi.findtext("MangaVolume") == "007"
        assert mi.find("Manga") is mi.find("BlackAndWhite") is None


async def test_optional_comicinfo_flags_keep_separate_states(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<Manga>YesAndRightToLeft</Manga>",
            mi_extra="<MangaVolume>8</MangaVolume>",
        )
        original = path.read_bytes()
        pending = await preview(factory, issue)
        rows = {r.key: r for r in pending.editor_fields}
        assert {"issue.black_and_white", "issue.manga"} <= rows.keys()
        assert set(rows["issue.black_and_white"].allowed_values) == {"Yes", "No", "Unknown"}
        assert set(rows["issue.manga"].allowed_values) == {
            "Yes",
            "No",
            "Unknown",
            "YesAndRightToLeft",
        }
        assert not rows["issue.black_and_white"].differs and rows["issue.manga"].differs
        assert {o.source for o in rows["issue.manga"].options} == {"library", "ComicInfo.xml"}
        changes = {
            "black_and_white": {"source": "custom", "value": "No"},
            "manga": {"source": "ComicInfo.xml"},
        }
        assert (await preview(factory, issue, changes)).ready and path.read_bytes() == original
        await edit(factory, issue, changes)
        ci, mi = documents(path)
        assert (ci.findtext("BlackAndWhite"), ci.findtext("Manga")) == ("No", "YesAndRightToLeft")
        assert (
            mi.findtext("MangaVolume") == "8"
            and mi.find("Manga") is mi.find("BlackAndWhite") is None
        )
        before_refresh = path.read_bytes(), path.stat().st_mtime_ns
        adapter = IssueAdapter(
            ProviderIssueRead(
                source=MetadataSource.METRON_API,
                identity_namespace=IdentityNamespace.METRON,
                external_id="42",
                series_external_id="12",
                issue_number_text="50-X",
            )
        )
        async with factory() as session:
            await refresh_issue_from_sources(
                session, issue, gcd_api_enabled=False, registry=reader(adapter)
            )
            await session.commit()
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before_refresh
        async with factory() as session:
            row = await session.get(Issue, issue)
            assert (row.black_and_white, row.manga) == ("No", "YesAndRightToLeft")
        saved = await preview(factory, issue)
        assert saved.ready and all(
            f.overridden and not f.differs
            for f in saved.editor_fields
            if f.key in {"issue.black_and_white", "issue.manga"}
        )
        await edit(factory, issue, {"black_and_white": {"source": "custom", "value": "Unknown"}})
        assert documents(path)[0].findtext("BlackAndWhite") == "Unknown"
        await edit(factory, issue, {"black_and_white": {"source": "clear"}})
        assert documents(path)[0].find("BlackAndWhite") is None
        assert documents(path)[0].findtext("Manga") == "YesAndRightToLeft"
        sig = path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns
        assert await edit(factory, issue, {"manga": {"source": "reset"}}) == "override_released"
        assert (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) == sig


async def test_invalid_legacy_flag_is_not_adopted_or_silently_replaced(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(factory, plan, path, "", "", ci_extra="<Manga>RTL</Manga><BlackAndWhite/>")
        report = await preview(factory, issue)
        rows = {r.key: r for r in report.editor_fields}
        assert report.ready and {"issue.manga", "issue.black_and_white"} <= rows.keys()
        assert any(o.value == "RTL" and not o.selectable for o in rows["issue.manga"].options)
        assert any(
            o.value == "Unknown" and o.selectable for o in rows["issue.black_and_white"].options
        )
        for field, action in (
            ("manga", {"source": "ComicInfo.xml"}),
            ("manga", {"source": "custom", "value": "RTL"}),
            ("black_and_white", {"source": "custom", "value": "YesAndRightToLeft"}),
            ("manga", {"source": "MetronInfo.xml"}),
        ):
            with pytest.raises(IssueMetadataEditError):
                await preview(factory, issue, {field: action})
        await edit(factory, issue, {"black_and_white": {"source": "ComicInfo.xml"}})
        ci, _ = documents(path)
        assert ci.findtext("Manga") == "RTL" and ci.findtext("BlackAndWhite") == "Unknown"
        await edit(factory, issue, {"manga": {"source": "custom", "value": "Yes"}})
        assert documents(path)[0].findtext("Manga") == "Yes"
        await source(factory, plan, path, "", "", ci_extra="<BlackAndWhite>Unknown</BlackAndWhite>")
        changed = await preview(factory, issue)
        assert not changed.ready and any(c.key == "xml.Manga" for c in changed.conflicts)
        await edit(factory, issue, {"manga": {"source": "library"}})
        assert (
            documents(path)[0].findtext("Manga") == "Yes" and (await preview(factory, issue)).ready
        )


async def test_legacy_identifier_in_flag_keeps_protection(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(factory, plan, path, "", "", ci_extra="<Manga>[CVDB123]</Manga>")
        report = await preview(factory, issue)
        row = next(r for r in report.editor_fields if r.key == "issue.manga")
        assert report.ready and not row.editable and "identifier" in row.reason
        with pytest.raises(IssueMetadataEditError, match="identifier"):
            await preview(factory, issue, {"manga": {"source": "clear"}})
        await edit(factory, issue, {"black_and_white": {"source": "custom", "value": "Yes"}})
        assert documents(path)[0].findtext("Manga") == "[CVDB123]"
