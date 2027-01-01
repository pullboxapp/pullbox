"""Managed credit additions must never authorize a loss or an unrelated rewrite."""

import os
from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.config import SystemConfig
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.schemas.metadata_credits import parse_credits
from pullbox.schemas.metadata_snapshot import FieldOrigin, field_domain
from pullbox.services.archive_metadata_preservation import ArchiveMetadataRenderError
from pullbox.services.archive_metadata_publication import (
    ArchivePublicationError,
    PublicationState,
    publish_archive_publication,
)
from pullbox.services.issue_file_metadata import (
    prepare_file_metadata,
    recover_file_metadata,
    write_file_metadata,
)
from pullbox.services.issue_metadata_editor import issue_library_revision
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    load_metadata_baseline,
    save_metadata_baselines,
)
from pullbox.services.metadata_credits import read_issue_credits, write_issue_credits
from pullbox.services.metadata_sync import inspect_issue_sync, pair_review_reason
from pullbox.services.series_metadata_propagation_rendering import REFRESH_FIELDS
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared, record
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress

pytest_plugins = ["conftest_security"]

PREVIOUS = (
    "<ComicInfo><Number>50-X</Number><Writer>Rob Liefeld</Writer>"
    "<Inker>Rob Liefeld</Inker><CoverArtist>Rob Liefeld</CoverArtist></ComicInfo>"
)
ADDITIONS = parse_credits(
    [
        {"name": "Drew Gill", "role": "designer, production"},
        {"name": "Rob Liefeld", "role": "artist, cover, inker, penciller, writer"},
    ]
)


async def seed(factory, plan, case, *, credits=ADDITIONS):
    iid = plan.target.binding.metadata.issues[0].local_id
    saved = await record(factory, plan)
    async with factory.begin() as session:
        await publish_archive_publication(session, saved.operation_id)
    assert await recover_file_metadata(factory, saved.operation_id) == PublicationState.FINALIZED
    async with factory.begin() as session:
        session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        old = await load_metadata_baseline(session, MetadataEntityKind.ISSUE, iid)
        if case == "drop":
            credits = parse_credits([credits[0], {"name": "Rob Liefeld", "role": "cover, writer"}])
        if case == "ambiguous":
            credits = parse_credits([*credits, {"name": "ROB LIEFELD", "role": "writer"}])
        await write_issue_credits(session, {iid: credits})
        if case != "unverified":
            origin = FieldOrigin(
                field="credits",
                domain=field_domain(MetadataEntityKind.ISSUE, "credits"),
                source=None if case == "locked" else MetadataSource.METRON_API,
                user_override=case == "locked",
                observed_at=datetime.now(UTC),
            )
            snap = old.snapshot.model_copy(
                update={
                    "origins": (*(o for o in old.snapshot.origins if o.field != "credits"), origin),
                    "values": old.snapshot.values.model_copy(update={"credits": credits}),
                }
            )
            await save_metadata_baselines(session, [MetadataBaselineWrite(iid, snap, old.revision)])
        if case == "extra_id":
            verified = dict(
                identity_namespace="gcd",
                verification_state="verified",
                evidence_kind="provider_result",
            )
            session.add(
                SeriesExternalIdentity(
                    series_id=plan.target.binding.metadata.series.local_id,
                    external_id="2999",
                    **verified,
                )
            )
            session.add(IssueExternalIdentity(issue_id=iid, external_id="12", **verified))
    return iid


@pytest.mark.parametrize(
    "case",
    [
        "single",
        "empty",
        "extra_id",
        "missing_id",
        "missing_parent",
        "other_title",
        "different_editor",
        "existing",
        "unknown_role",
    ],
)
async def test_identified_credit_projection_preserves_editor_billing(sec_db, tmp_path, case):
    roster = parse_credits(
        [
            {"name": "Ari", "role": "writer, cover"},
            {"name": "Bea", "role": "senior group editor"},
            {"name": "Cam", "role": "editorial assistant"},
            {"name": "Dev", "role": "associate editor"},
            {
                "name": "Eli",
                "role": "design & production" if case != "unknown_role" else "unlisted role",
            },
        ]
    )
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = await seed(sec_db, plan, "auto", credits=roster)
        title = "Other" if case == "other_title" else "Example - Crew"
        billed = "Other, Bea" if case == "different_editor" else "Dev, Bea"
        parent = "" if case == "missing_parent" else "[cv_vol_id:300]"
        comic = (
            f"<ComicInfo><Series>{title}</Series><Number>50-X</Number>"
            "<Count>0</Count><Format>Single Issue</Format>"
            f"<Writer>Ari</Writer><Editor>{billed}</Editor>"
            f"<Notes>{parent} [cv_issue_id:400]</Notes></ComicInfo>"
        )
        cv = "" if case == "extra_id" else '<ID source="Comic Vine">400</ID>'
        ids = (
            ""
            if case == "missing_id"
            else f'<IDS><ID source="Metron" primary="true">42</ID>{cv}</IDS>'
        )
        series_id = "" if case == "missing_id" else ' id="12"'
        previous = (
            "<Credits><Credit><Creator>Unlisted</Creator><Roles><Role>Artist</Role></Roles></Credit></Credits>"
            if case == "existing"
            else ""
        )
        with ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", b"page bytes")
            archive.writestr("ComicInfo.xml", comic)
            if case != "single":
                archive.writestr(
                    "MetronInfo.xml",
                    f"<MetronInfo>{ids}<Series{series_id}><Name>Example: Crew</Name>"
                    "<SortName>Example</SortName><StartYear>1992</StartYear>"
                    "<Format>Single Issue</Format></Series>"
                    f"<Number>50-X</Number>{previous}</MetronInfo>",
                )
        async with sec_db.begin() as db:
            parent_series = await db.get(Series, sid)
            parent_series.title = "Example: Crew"
            parent_series.comicvine_id = 300
            (await db.get(Issue, iid)).comicvine_id = 400
            attrs = dict(
                identity_namespace="comicvine",
                verification_state="verified",
                evidence_kind="provider_result",
            )
            db.add(SeriesExternalIdentity(series_id=sid, external_id="300", **attrs))
            db.add(IssueExternalIdentity(issue_id=iid, external_id="400", **attrs))
            file = await db.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        before = path.read_bytes()
        async with sec_db() as db:
            if case == "empty":
                narrow = await prepare_file_metadata(
                    db, iid, propagation_fields=frozenset({"title"})
                )
                assert all("Credits" not in row.field for row in narrow.preview.changes)
                with pytest.raises(ArchiveMetadataRenderError) as exc:
                    await prepare_file_metadata(
                        db, iid, propagation_fields=REFRESH_FIELDS, check_catalog_count=True
                    )
                assert exc.value.code == "propagation_pair_required"
            auto = await prepare_file_metadata(db, iid, automatic_pair=True)
            opened = await inspect_issue_sync(db, iid)
        assert path.read_bytes() == before
        if case == "extra_id":
            assert auto.preview.credit_additions and "Creator credits" in pair_review_reason(auto)
            return
        if case not in {"single", "empty", "unknown_role"}:
            assert pair_review_reason(auto)
            assert not auto.preview.credit_additions and not opened.preview.credit_additions
            return
        assert auto.preview.credit_additions and not auto.preview.credit_removals
        assert not opened.preview.conflicts
        assert not pair_review_reason(auto)
        await write_file_metadata(
            sec_db,
            iid,
            auto.preview.review_key,
            uuid4(),
            limit=1000000,
            automatic_pair=True,
            check_control=no_control,
            progress=no_progress,
        )
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Editor") == "Dev, Bea"
            assert ci.findtext("CoverArtist") == ci.findtext("Writer") == "Ari"
            assert ci.find("Penciller") is None
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert {
                row.findtext("Creator"): [role.text for role in row.findall("Roles/Role")]
                for row in mi.findall("Credits/Credit")
            } == {
                "Ari": ["Cover", "Writer"],
                "Bea": ["Group Editor"],
                "Cam": ["Assistant Editor"],
                "Dev": ["Associate Editor"],
                "Eli": [] if case == "unknown_role" else ["Designer", "Production"],
            }
        async with sec_db() as db:
            assert (await read_issue_credits(db, [iid]))[iid] == roster
            after = await inspect_issue_sync(db, iid)
            assert after.preview.unchanged and not after.preview.conflicts
            assert not after.preview.credit_removals


def change_bytes(path):
    stat = path.stat()
    data = path.read_bytes()
    assert b"page bytes" in data
    path.write_bytes(data.replace(b"page bytes", b"page other"))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


@pytest.mark.parametrize(
    "case", ["add", "missing_id", "lost_role", "locked_summary", "different", "large"]
)
async def test_identified_single_xml_omnibus(sec_db, tmp_path, case):
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
    from pullbox.services.issue_library_editor import issue_editor_state, save_issue_library
    from tests.api.test_legacy_catalog_count_sync import legacy_copy

    short = "The finale!"
    full = short + "\n\nCollecting Example #1-7, and Another #1."
    if case == "different":
        full = short + " A different ending."
    marker = "[cv_vol_id:300]" if case == "missing_id" else "[cv_vol_id:300] [cv_issue_id:400]"
    xml = (
        f"<Series>Example</Series><Notes>{marker}</Notes><Writer>Scott Snyder</Writer>"
        f"<Summary>{full}</Summary>"
    )
    if case == "lost_role":
        xml += "<Inker>Scott Snyder</Inker>"
    if case == "locked_summary":
        xml += "<Format>Trade Paper Back</Format>"
    roster = (
        "Scott Snyder | writer\nGreg Capullo | penciller, cover penciller\n"
        "Marie Javins | editor-in-chief"
    )
    if case == "large":
        roster += "".join(f"\nWriter {n} | writer" for n in range(131))
    async with legacy_copy(sec_db, tmp_path, count=2, provisional=False, credits=xml) as (
        path,
        _,
        iid,
    ):
        async with sec_db.begin() as session:
            state = await issue_editor_state(session, iid)
            await save_issue_library(
                session,
                iid,
                IssueMetadataEditorReview.model_validate(
                    {
                        "library_revision": issue_library_revision(state),
                        "edits": {
                            "credits": {"source": "custom", "value": roster, "protect": True},
                            "prices": {
                                "source": "custom",
                                "protect": True,
                                "value": "US 125.00 USD\nCA 163.00 CAD",
                            },
                            "description": {
                                "source": "custom",
                                "value": short,
                                "protect": case == "locked_summary",
                            },
                        },
                    }
                ),
            )
        before = path.read_bytes()
        async with sec_db() as session:
            view = await inspect_issue_sync(session, iid)
            auto = await prepare_file_metadata(session, iid, automatic_pair=True)
        assert path.read_bytes() == before
        for plan in (auto, view):
            conflicts = {row.key: row for row in plan.preview.conflicts if not row.fill_source}
            assert ("issue.credits" in conflicts) == (case in {"lost_role", "missing_id"})
            assert "xml.Prices" not in conflicts
            if case == "locked_summary":
                assert "series.series_type" in conflicts and "issue.description" in conflicts
                assert plan.issue.values.description == short
            if case == "different":
                assert "issue.description" in conflicts
        if case not in {"add", "large"}:
            assert pair_review_reason(auto)
            if case == "locked_summary":
                row = next(c for c in view.preview.conflicts if c.key == "issue.description")
                assert "Unlock Summary" in row.note and not row.fill_source
            return
        assert auto.preview.ready and auto.issue.values.description == full
        assert view.preview.credit_additions and not view.preview.credit_removals
        assert (
            next(r for r in view.preview.conflicts if r.key == "issue.description").fill_source
            == "ComicInfo.xml"
        )
        editor = None
        if case == "large":
            assert pair_review_reason(auto)  # Large change sets still require an explicit review.
            editor = ManagedIssueReview.model_validate(
                {
                    "library_revision": issue_library_revision(view.target.binding.metadata),
                    "file_revision": view.preview.editor_file_revision,
                    "edits": {"description": {"source": "custom", "value": full, "protect": False}},
                }
            )
            async with sec_db() as session:
                auto = await prepare_file_metadata(session, iid, editor=editor)
            assert auto.preview.ready and not auto.preview.editor_direct_save
        else:
            assert not pair_review_reason(auto)
        await write_file_metadata(
            sec_db,
            iid,
            auto.preview.review_key,
            uuid4(),
            limit=1000000,
            automatic_pair=editor is None,
            editor=editor,
            check_control=no_control,
            progress=no_progress,
        )
        with ZipFile(path) as z:
            assert z.read("page.jpg") == b"page bytes"
            ci = fromstring(z.read("ComicInfo.xml"))
            mi = fromstring(z.read("MetronInfo.xml"))
            assert "Scott Snyder" in ci.findtext("Writer").split(", ")
            assert ci.findtext("Penciller") == "Greg Capullo"
            assert len(mi.findall("Credits/Credit")) == (134 if case == "large" else 3)
            assert ci.findtext("Summary") == mi.findtext("Summary") == full
            assert [(x.get("country"), x.text) for x in mi.findall("Prices/Price")] == [
                ("US", "125.00"),
                ("CA", "163.00"),
            ]
            assert "Editor In Chief" in [r.text for r in mi.findall("Credits/Credit/Roles/Role")]
        async with sec_db() as session:
            after = await inspect_issue_sync(session, iid)
            assert after.preview.unchanged and not after.preview.conflicts
            assert {"credits", "prices"} <= {
                o.field for o in after.issue.origins if o.user_override
            }
            assert any(c.role == "editor-in-chief" for c in after.issue.values.credits)


async def test_missing_prices_can_sync_into_an_existing_pair(sec_db, tmp_path):
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
    from pullbox.services.issue_library_editor import issue_editor_state, save_issue_library

    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        saved = await record(sec_db, plan)
        async with sec_db.begin() as session:
            await publish_archive_publication(session, saved.operation_id)
        assert await recover_file_metadata(sec_db, saved.operation_id) == PublicationState.FINALIZED
        before = path.read_bytes()
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            await session.flush()
            state = await issue_editor_state(session, iid)
            await save_issue_library(
                session,
                iid,
                IssueMetadataEditorReview.model_validate(
                    {
                        "library_revision": issue_library_revision(state),
                        "edits": {
                            "prices": {
                                "source": "custom",
                                "value": "US 125.00 USD",
                                "protect": True,
                            }
                        },
                    }
                ),
            )
        async with sec_db() as session:
            auto = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert auto.preview.changes and all(c.before is None for c in auto.preview.changes)
            assert not pair_review_reason(auto), auto.preview.changes
        assert path.read_bytes() == before


@pytest.mark.parametrize(
    "case",
    [
        "auto",
        "managed",
        "extra_id",
        "drop",
        "locked",
        "unverified",
        "ambiguous",
        "changed",
        "stale",
    ],
)
async def test_additions_require_last_write_and_exact_retained_roles(sec_db, tmp_path, case):
    async with prepared(sec_db, tmp_path, comicinfo=PREVIOUS) as (path, _, plan):
        iid = await seed(sec_db, plan, case)
        if case == "changed":
            change_bytes(path)
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            auto = await prepare_file_metadata(session, iid, automatic_pair=True)
            if case in {"drop", "locked", "unverified", "ambiguous", "changed"}:
                for view in (opened, auto):
                    assert any(c.key == "issue.credits" for c in view.preview.conflicts)
                assert path.read_bytes() == before
                return
            assert opened.preview.ready and not opened.preview.conflicts
            assert opened.preview.credit_additions == [
                "Drew Gill (designer)",
                "Drew Gill (production)",
                "Rob Liefeld (artist)",
                "Rob Liefeld (penciller)",
            ]
            assert auto.preview.ready and auto.issue.values.credits == ADDITIONS
            assert path.read_bytes() == before
            if case == "extra_id":
                assert "Creator credits" in pair_review_reason(auto)
                return
            assert not pair_review_reason(auto), auto.preview.changes
            editor = None
            if case == "managed":
                editor = ManagedIssueReview(
                    library_revision=issue_library_revision(opened.target.binding.metadata),
                    file_revision=opened.preview.editor_file_revision,
                    sync_file=True,
                )
                auto = await prepare_file_metadata(session, iid, editor=editor)

        async def write():
            await write_file_metadata(
                sec_db,
                iid,
                auto.preview.review_key,
                uuid4(),
                limit=1000000,
                editor=editor,
                automatic_pair=not editor,
                check_control=no_control,
                progress=no_progress,
            )

        if case == "stale":
            change_bytes(path)
            altered = path.read_bytes()
            with pytest.raises(ArchivePublicationError):
                await write()
            assert path.read_bytes() == altered
            return
        await write()
        with ZipFile(path) as z:
            assert z.read("page.jpg") == b"page bytes"
            ci = fromstring(z.read("ComicInfo.xml"))
            assert all(
                ci.findtext(tag) == "Rob Liefeld"
                for tag in ("Penciller", "Writer", "Inker", "CoverArtist")
            )
            mi = fromstring(z.read("MetronInfo.xml"))
            assert {
                c.findtext("Creator"): ", ".join(r.text.lower() for r in c.findall("Roles/Role"))
                for c in mi.findall("Credits/Credit")
            } == {c.name: c.role for c in ADDITIONS}
        async with sec_db() as session:
            reopened = await inspect_issue_sync(session, iid)
            assert reopened.preview.unchanged and not reopened.preview.credit_additions
            assert (await read_issue_credits(session, [iid]))[iid] == ADDITIONS
            assert not reopened.target.binding.metadata.issues[0].overrides


@pytest.mark.parametrize("change", ["library", "combine", "custom", "clear"])
async def test_recommend_preserving_editor_and_show_exact_credit_losses(sec_db, tmp_path, change):
    xml = (
        "<ComicInfo><Number>50-X</Number><Penciller>Jason Felix</Penciller>"
        "<CoverArtist>Jason Felix</CoverArtist><Editor>Sandy King</Editor></ComicInfo>"
    )
    async with prepared(sec_db, tmp_path, comicinfo=xml) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            await write_issue_credits(
                session, {iid: parse_credits([{"name": "Jason Felix", "role": "artist, cover"}])}
            )
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            row = next(c for c in opened.preview.conflicts if c.key == "issue.credits")
            assert row.suggest_combine and row.selected is None and not row.fill_source
            assert (
                row.combined_value == "Jason Felix | artist, cover, penciller\nSandy King | editor"
            )
            options = {o.source: o.credit_removals for o in row.options}
            assert options["library"] == ["Jason Felix (penciller)", "Sandy King (editor)"]
            assert options["ComicInfo.xml"] == ["Jason Felix (artist)"]
            edit = {"source": change, "protect": False}
            if change in ("combine", "custom"):
                edit.update(
                    source="custom",
                    value=row.combined_value
                    if change == "combine"
                    else "Jason Felix | artist, cover, penciller",
                )
            review = ManagedIssueReview.model_validate(
                dict(
                    library_revision=issue_library_revision(opened.target.binding.metadata),
                    edits={"credits": edit},
                )
            )
            selected = await prepare_file_metadata(session, iid, editor=review)
            assert selected.preview.ready
            expected = {
                "combine": [],
                "library": options["library"],
                "custom": ["Sandy King (editor)"],
                "clear": [
                    "Jason Felix (artist)",
                    "Jason Felix (cover)",
                    "Jason Felix (penciller)",
                    "Sandy King (editor)",
                ],
            }
            assert selected.preview.credit_removals == expected[change]
            if change != "combine":
                assert not selected.preview.editor_direct_save
        assert path.read_bytes() == before
