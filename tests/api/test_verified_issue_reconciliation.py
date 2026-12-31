"""Only repair an identified comic when the complete texts and credits support it."""

from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import delete, select

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models import CreatorCredit, CreatorProfile, Issue
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_credits import parse_credits
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_credits import read_issue_credits, write_issue_credits
from pullbox.services.metadata_sync import inspect_issue_sync, pair_review_reason
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_legacy_catalog_count_sync import legacy_copy
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress

pytest_plugins = ["conftest_security"]

HEADER = "<Series>Example</Series><Notes>[cv_vol_id:300] [cv_issue_id:400]</Notes>"
SUMMARY = "OUT OF CONTROL!\n\nThe crew's here... or are they?"


async def baseline(db, iid, *, locked=False, locg=False):
    if locg:
        claim = dict(
            identity_namespace="locg",
            verification_state="verified",
            evidence_kind="provider_result",
        )
        db.add(IssueExternalIdentity(issue_id=iid, external_id="555", **claim))
        db.add(
            SeriesExternalIdentity(
                series_id=(await db.get(Issue, iid)).series_id, external_id="666", **claim
            )
        )
        await db.flush()
    member = (await issue_editor_state(db, iid)).issues[0]
    snapshot = MetadataSnapshot(
        entity_kind=MetadataEntityKind.ISSUE,
        identities=member.identities,
        values=member.values,
        origins=tuple(
            FieldOrigin(
                field=field,
                domain=field_domain(MetadataEntityKind.ISSUE, field),
                observed_at=datetime.now(UTC),
                source=None if locked or locg else MetadataSource.COMICVINE_API,
                provider_managed=locg,
                copied_from="locg" if locg else None,
                user_override=locked,
            )
            for field in ("description", "credits")
            if getattr(member.values, field)
        ),
    )
    await save_metadata_baselines(db, [MetadataBaselineWrite(iid, snapshot)])


async def sync(factory, iid, auto):
    await write_file_metadata(
        factory,
        iid,
        auto.preview.review_key,
        uuid4(),
        limit=1000000,
        automatic_pair=True,
        check_control=no_control,
        progress=no_progress,
    )
    async with factory() as db:
        again = await inspect_issue_sync(db, iid)
        assert again.preview.unchanged and not again.preview.conflicts


@pytest.mark.parametrize(
    ("case", "file_summary"),
    [
        ("flat", "OUT OF CONTROL!The crew\u2019s here\u2026or are they?"),
        ("reverse", SUMMARY),
        ("paragraph", SUMMARY.replace("\n\n", " ")),
        ("moved", "OUT OF CONTROL! The crew's here...\n\nor are they?"),
        ("changed", "OUT OF CONTROL.The crew's here... or are they?"),
        ("extra", SUMMARY + " More details."),
        ("word", "OUT OF CONTROL!\n\nThe crews here... or are they?"),
        ("locked", SUMMARY.replace("\n\n", "")),
        ("unidentified", SUMMARY.replace("\n\n", "")),
    ],
)
async def test_identified_summary_retains_existing_paragraphs(sec_db, tmp_path, case, file_summary):
    header = HEADER.replace("[cv_vol_id:300]", "") if case == "unidentified" else HEADER
    xml = f"{header}<Summary>{file_summary}</Summary>"
    async with legacy_copy(sec_db, tmp_path, count=2, provisional=False, credits=xml) as (
        path,
        _,
        iid,
    ):
        async with sec_db.begin() as db:
            (await db.get(Issue, iid)).description = (
                SUMMARY.replace("\n\n", "") if case == "reverse" else SUMMARY
            )
            await db.flush()
            await baseline(db, iid, locked=case == "locked", locg=case == "paragraph")
        before = path.read_bytes()
        async with sec_db() as db:
            auto = await prepare_file_metadata(db, iid, automatic_pair=True)
            editor = await inspect_issue_sync(db, iid)
        assert before == path.read_bytes()
        for plan in (auto, editor):
            assert any(
                c.key == "issue.description" and not c.fill_source for c in plan.preview.conflicts
            ) == (case not in {"flat", "paragraph", "reverse"})
        if case not in {"flat", "paragraph", "reverse"}:
            assert pair_review_reason(auto)
            return
        if case == "reverse":
            assert (
                next(
                    c for c in editor.preview.conflicts if c.key == "issue.description"
                ).fill_source
                == "ComicInfo.xml"
            )
        assert not pair_review_reason(auto)
        await sync(sec_db, iid, auto)
        with ZipFile(path) as archive:
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                assert fromstring(archive.read(name)).findtext("Summary") == SUMMARY


@pytest.mark.parametrize(
    ("case", "embedded", "safe"),
    [
        ("spacing", "First\u2014not last!Next...really?", True),
        ("word", "First\u2014notlast!Next...really?", False),
        ("punctuation", "First\u2014not last.Next...really?", False),
        ("paragraph", "First\u2014not last!Next...\n\nreally?", False),
        ("locked", "First\u2014not last!Next...really?", False),
        ("unidentified", "First\u2014not last!Next...really?", False),
    ],
)
async def test_summary_dash_spacing_requires_intact_verified_text(
    sec_db, tmp_path, case, embedded, safe
):
    summary = "First \u2014 not last!\n\nNext... really?"
    header = HEADER if case != "unidentified" else "<Series>Example</Series>"
    xml = f"{header}<Summary>{embedded}</Summary>"
    async with legacy_copy(sec_db, tmp_path, count=2, provisional=False, credits=xml) as (
        path,
        _,
        iid,
    ):
        async with sec_db.begin() as db:
            (await db.get(Issue, iid)).description = summary
            await db.flush()
            await baseline(db, iid, locked=case == "locked", locg=case != "locked")
        before = path.read_bytes()
        async with sec_db() as db:
            auto = await prepare_file_metadata(db, iid, automatic_pair=True)
            editor = await inspect_issue_sync(db, iid)
        assert before == path.read_bytes()
        assert (pair_review_reason(auto) is None) == safe
        assert any(c.key == "issue.description" for c in editor.preview.conflicts) != safe
        if safe:
            await sync(sec_db, iid, auto)
            with ZipFile(path) as archive:
                for name in ("ComicInfo.xml", "MetronInfo.xml"):
                    assert fromstring(archive.read(name)).findtext("Summary") == summary


async def registry_credit(db, iid, sid, name, role, scope, key):
    identity = await db.scalar(
        select(IssueExternalIdentity.id).where(
            IssueExternalIdentity.issue_id == iid,
            IssueExternalIdentity.identity_namespace == "comicvine",
        )
    )
    parent = await db.scalar(
        select(SeriesExternalIdentity.id).where(
            SeriesExternalIdentity.series_id == sid,
            SeriesExternalIdentity.identity_namespace == "comicvine",
        )
    )
    profile = CreatorProfile(namespace="comicvine", external_id=str(key), name=name)
    db.add(profile)
    await db.flush()
    db.add(
        CreatorCredit(
            identity_id=identity,
            parent_id=parent,
            profile_id=profile.id,
            source="comicvine_api",
            credit_key=str(key),
            position=key,
            credited_as=name,
            role=role,
            raw_role=role,
            scope=scope,
        )
    )


@pytest.mark.parametrize(
    "case",
    [
        "verified",
        "cover_only",
        "supplement",
        "preview",
        "generic",
        "unverified",
        "ambiguous",
        "locked",
        "unidentified",
        "competing",
        "locg",
        "stale",
    ],
)
async def test_issue_registry_preserves_verified_xml_billing(sec_db, tmp_path, case):
    header = HEADER.replace("[cv_vol_id:300]", "") if case == "unidentified" else HEADER
    xml = header + "<Writer>Ari</Writer><Penciller>Bea</Penciller><CoverArtist>Cam</CoverArtist>"
    async with legacy_copy(sec_db, tmp_path, count=2, provisional=False, credits=xml) as (
        path,
        sid,
        iid,
    ):
        saved = parse_credits(
            [
                {"name": "Ari", "role": "writer"},
                {"name": "Bea", "role": "artist"},
                *([{"name": "Other", "role": "penciller"}] if case == "competing" else []),
            ]
        )
        async with sec_db.begin() as db:
            await write_issue_credits(db, {iid: saved})
            await db.flush()
            await baseline(db, iid, locked=case == "locked", locg=case == "locg")
            scope = {"cover_only": "cover", "supplement": "supplement", "preview": "preview"}
            await registry_credit(
                db,
                iid,
                sid,
                "Bea",
                "artist" if case == "generic" else "penciller",
                scope.get(case, "story"),
                1,
            )
            if case != "unverified":
                await registry_credit(db, iid, sid, "Cam", "cover", "cover", 2)
            if case == "ambiguous":
                await registry_credit(db, iid, sid, "Cam", "cover", "cover", 3)
        before = path.read_bytes()
        async with sec_db() as db:
            auto = await prepare_file_metadata(db, iid, automatic_pair=True)
            editor = await inspect_issue_sync(db, iid)
            assert (await read_issue_credits(db, [iid]))[iid] == saved
        assert before == path.read_bytes()
        for plan in (auto, editor):
            assert any(c.key == "issue.credits" for c in plan.preview.conflicts) == (
                case not in {"verified", "locg", "stale"}
            )
        if case not in {"verified", "locg", "stale"}:
            assert pair_review_reason(auto)
            return
        assert not pair_review_reason(auto)
        assert editor.preview.verified_credit_additions == ["Bea (penciller)", "Cam (cover)"]
        if case == "stale":
            async with sec_db.begin() as db:
                await db.execute(delete(CreatorCredit).where(CreatorCredit.credited_as == "Cam"))
            with pytest.raises(ArchivePublicationError) as exc:
                await sync(sec_db, iid, auto)
            assert exc.value.code == "approval_changed"
            assert path.read_bytes() == before
            return
        await sync(sec_db, iid, auto)
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("CoverArtist") == "Cam" and ci.findtext("Penciller") == "Bea"
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert {
                row.findtext("Creator"): [r.text for r in row.findall("Roles/Role")]
                for row in mi.findall("Credits/Credit")
            } == {"Ari": ["Writer"], "Bea": ["Artist", "Penciller"], "Cam": ["Cover"]}
            assert archive.read("page.jpg") == b"page bytes"
        async with sec_db() as db:
            assert (await read_issue_credits(db, [iid]))[iid] == parse_credits(
                [
                    *saved,
                    {"name": "Bea", "role": "penciller"},
                    {"name": "Cam", "role": "cover"},
                ]
            )
