"""Managed credit additions must never authorize a loss or an unrelated rewrite."""

import os
from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models.config import SystemConfig
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.schemas.metadata_credits import parse_credits
from pullbox.schemas.metadata_snapshot import FieldOrigin, field_domain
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


async def seed(factory, plan, case):
    iid = plan.target.binding.metadata.issues[0].local_id
    saved = await record(factory, plan)
    async with factory.begin() as session:
        await publish_archive_publication(session, saved.operation_id)
    assert await recover_file_metadata(factory, saved.operation_id) == PublicationState.FINALIZED
    async with factory.begin() as session:
        session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        old = await load_metadata_baseline(session, MetadataEntityKind.ISSUE, iid)
        credits = ADDITIONS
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


def change_bytes(path):
    stat = path.stat()
    data = path.read_bytes()
    assert b"page bytes" in data
    path.write_bytes(data.replace(b"page bytes", b"page other"))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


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
                assert pair_review_reason(auto)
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
