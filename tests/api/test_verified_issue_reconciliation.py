"""Only repair an identified comic when the complete texts and credits support it."""

from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import delete, select

from pullbox.core.archive_metadata import ArchiveMetadataFiles, MetadataFile
from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models import CreatorCredit, CreatorProfile, Issue
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.schemas.metadata_credits import parse_credits
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_file_metadata_review import identified_paired_summary
from pullbox.services.issue_library_editor import issue_editor_state, library_read
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_credits import read_issue_credits, write_issue_credits
from pullbox.services.metadata_sync import (
    inspect_issue_sync,
    pair_review_reason,
    safe_sync_correction,
)
from pullbox.services.summary_sync import restores_library_summary, restores_summary
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_legacy_catalog_count_sync import legacy_copy
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress

pytest_plugins = ["conftest_security"]

HEADER = "<Series>Example</Series><Notes>[cv_vol_id:300] [cv_issue_id:400]</Notes>"
SUMMARY = "OUT OF CONTROL!\n\nThe crew's here... or are they?"


async def baseline(db, iid, *, locked=False, locg=False, protected_number=False):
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
    if protected_number:
        lock = FieldOrigin(
            field="alternative_number",
            domain=field_domain(MetadataEntityKind.ISSUE, "alternative_number"),
            observed_at=datetime.now(UTC),
            user_override=True,
        )
        snapshot = snapshot.model_copy(update={"origins": (*snapshot.origins, lock)})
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
    ("case", "embedded", "safe"),
    [
        ("quotes", '"Run!"Next: Award\u2013winning \u2013 and more.', True),
        ("paragraph", '"Run!" Next: Award\u2013winning - and more.', True),
        ("word", '"Run!"Next: Awardwinning \u2013 and more.', False),
        ("punctuation", '"Run?"Next: Award-winning - and more.', False),
        ("unverified", '"Run!"Next: Award\u2013winning - and more.', False),
        ("locked", '"Run!"Next: Award\u2013winning - and more.', False),
    ],
)
async def test_verified_summary_typography(sec_db, tmp_path, case, embedded, safe):
    summary = "\u201cRun!\u201d\n\nNext: Award-winning \u2014 and more."
    header = HEADER if case != "unverified" else "<Series>Example</Series>"
    xml = f"{header}<Summary>{embedded}</Summary>"
    async with legacy_copy(sec_db, tmp_path, count=2, provisional=False, credits=xml) as (
        path,
        _,
        iid,
    ):
        async with sec_db.begin() as db:
            (await db.get(Issue, iid)).description = summary
            await db.flush()
            await baseline(db, iid, locked=case == "locked")
        async with sec_db() as db:
            auto = await prepare_file_metadata(db, iid, automatic_pair=True)
            editor = await inspect_issue_sync(db, iid)
        assert (pair_review_reason(auto) is None) == safe
        assert any(c.key == "issue.description" for c in editor.preview.conflicts) != safe
        if safe:
            await sync(sec_db, iid, auto)
            with ZipFile(path) as archive:
                for name in ("ComicInfo.xml", "MetronInfo.xml"):
                    assert fromstring(archive.read(name)).findtext("Summary") == summary


@pytest.mark.parametrize(
    ("case", "summary", "embedded", "safe"),
    [
        ("apostrophe", "There\u2019s another.", "There';s another.", True),
        ("ellipsis", "One...\n\n...and two.\n\nThree.", "One\u2026 and two. Three.", True),
        ("word", "One...\n\n...and two.", "One\u2026 or two.", False),
        ("reverse", "There';s another.", "There's another.", False),
        ("semicolon", "There's another.", "There's; another.", False),
        ("locked", "There\u2019s another.", "There';s another.", False),
        ("unidentified", "One...\n\n...and two.", "One\u2026 and two.", False),
        ("break", "One...\n\n...and two.", "One\u2026\n\nand two.", False),
        ("missing", "One...\n\n...and two.", "One and two.", False),
    ],
)
async def test_restore_only_verified_summary_defects(
    sec_db, tmp_path, case, summary, embedded, safe
):
    header = HEADER if case != "unidentified" else "<Series>Example</Series>"
    async with legacy_copy(
        sec_db,
        tmp_path,
        count=2,
        provisional=False,
        credits=f"{header}<Summary>{embedded}</Summary>",
    ) as (path, _, iid):
        async with sec_db.begin() as db:
            (await db.get(Issue, iid)).description = summary
            await db.flush()
            await baseline(db, iid, locked=case == "locked", locg=case != "locked")
        async with sec_db() as db:
            auto = await prepare_file_metadata(db, iid, automatic_pair=True)
            editor = await inspect_issue_sync(db, iid)
        assert (pair_review_reason(auto) is None) == safe
        assert any(c.key == "issue.description" for c in editor.preview.conflicts) != safe
        if safe:
            await sync(sec_db, iid, auto)
            with ZipFile(path) as archive:
                for name in ("ComicInfo.xml", "MetronInfo.xml"):
                    assert fromstring(archive.read(name)).findtext("Summary") == summary


@pytest.mark.parametrize(
    "case", ["paired", "missing_parent", "different", "locked", "changed_word"]
)
async def test_summary_requires_agreeing_files_and_verified_pair(sec_db, tmp_path, case):
    summary = "The crew\u2019s leader\u2014alone\u2014returns."
    embedded = "The crew's leader \u2014 alone \u2014 returns."
    if case == "changed_word":
        embedded = embedded.replace("leader", "captain")
    parent = "" if case == "missing_parent" else "<Notes>[cv_vol_id:300]</Notes>"
    mi_summary = "A different sentence." if case == "different" else embedded
    mi = (
        '<MetronInfo><IDS><ID source="Comic Vine" primary="true">400</ID>'
        '<ID source="Metron">42</ID></IDS>'
        '<Series id="300"><Name>Example</Name><IssueCount>2</IssueCount>'
        "<StartYear>1992</StartYear></Series>"
        f"<Number>50-X</Number><Summary>{mi_summary}</Summary></MetronInfo>"
    )
    async with legacy_copy(
        sec_db,
        tmp_path,
        count=2,
        provisional=False,
        metron_xml=mi,
        credits=(
            f"<Series>Example</Series><Format>Single Issue</Format>{parent}"
            f"<Summary>{embedded}</Summary>"
        ),
    ) as (path, _, iid):
        async with sec_db.begin() as db:
            (await db.get(Issue, iid)).description = summary
            await db.flush()
            await baseline(db, iid, locked=case == "locked")
        async with sec_db() as db:
            auto = await prepare_file_metadata(db, iid, automatic_pair=True)
            editor = await inspect_issue_sync(db, iid)
        for plan in (auto, editor):
            assert any(c.key == "issue.description" for c in plan.preview.conflicts) == (
                case != "paired"
            )
        if case == "paired":
            # The separate addition of an issue ID in Notes still needs approval.
            assert pair_review_reason(auto)
            summaries = [c for c in auto.preview.changes if c.field.endswith("/Summary[1]")]
            assert len(summaries) == 2 and all(safe_sync_correction(auto, c) for c in summaries)
            review = ManagedIssueReview(
                library_revision=library_read(editor.target.binding.metadata).revision,
                edits={},
            )
            await write_file_metadata(
                sec_db,
                iid,
                editor.preview.review_key,
                uuid4(),
                limit=1000000,
                check_control=no_control,
                progress=no_progress,
                editor=review,
            )
            with ZipFile(path) as archive:
                for name in ("ComicInfo.xml", "MetronInfo.xml"):
                    assert fromstring(archive.read(name)).findtext("Summary") == summary


async def test_paired_summary_rejects_unverified_or_inconsistent_identity(sec_db, tmp_path):
    async with legacy_copy(sec_db, tmp_path, count=2, provisional=False) as (_, _, iid):
        async with sec_db() as db:
            plan = await prepare_file_metadata(db, iid, automatic_pair=True)
        ci = (
            "<ComicInfo><Series>Example</Series><Number>50-X</Number>"
            "<Notes>[cv_vol_id:300]</Notes><Summary>Synopsis</Summary></ComicInfo>"
        )
        mi = (
            '<MetronInfo><IDS><ID source="Comic Vine" primary="true">400</ID></IDS>'
            '<Series id="300"><Name>Example</Name></Series><Number>50-X</Number>'
            "<Summary>Synopsis</Summary></MetronInfo>"
        )

        def identified(left, right):
            archive = reconcile_archive_metadata(
                ArchiveMetadataFiles(
                    MetadataFile("ComicInfo.xml", 1, left.encode()),
                    MetadataFile("MetronInfo.xml", 1, right.encode()),
                )
            )
            return identified_paired_summary(plan.target.binding.metadata, archive, plan.issue)

        assert identified(ci, mi)
        assert not identified(ci, mi.replace("400", "401"))
        assert not identified(ci.replace("300", "301"), mi)
        assert not identified(ci.replace("50-X", "51"), mi)
        assert not identified(ci, mi.replace("Example", "Other"))
        assert not identified(ci.replace("</Notes>", " [cv_issue_id:401]</Notes>"), mi)


async def test_issue_title_cleanup_requires_review_and_retains_title(sec_db, tmp_path):
    title = "The Forgotten"
    body = "Old legends-always.\n\nWho knows?"
    xml = HEADER + "<Summary>Old legends\u2014always. Who knows?</Summary>"
    async with legacy_copy(sec_db, tmp_path, count=2, provisional=False, credits=xml) as (
        path,
        _,
        iid,
    ):
        async with sec_db.begin() as db:
            issue = await db.get(Issue, iid)
            issue.title = title
            issue.description = title + "\n\n" + body
            await db.flush()
            await baseline(db, iid, locg=True)
        original = path.read_bytes()
        async with sec_db() as db:
            auto = await prepare_file_metadata(db, iid, automatic_pair=True)
            assert any(c.key == "issue.description" for c in auto.preview.conflicts)
            opened = await inspect_issue_sync(db, iid)
            row = next(c for c in opened.preview.conflicts if c.key == "issue.description")
            assert not row.fill_source and not row.selected
            suggestion = row.summary_cleanup
            assert suggestion and suggestion.summary == body and suggestion.notes == title
            review = ManagedIssueReview.model_validate(
                dict(
                    library_revision=library_read(opened.target.binding.metadata).revision,
                    file_revision=opened.preview.editor_file_revision,
                    edits={
                        "description": dict(
                            source="custom", value=suggestion.summary, protect=False
                        ),
                        "notes": dict(source="custom", value=suggestion.notes, protect=False),
                    },
                )
            )
            plan = await prepare_file_metadata(db, iid, editor=review)
            assert plan.preview.ready
        assert path.read_bytes() == original
        await write_file_metadata(
            sec_db,
            iid,
            plan.preview.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=review,
        )
        with ZipFile(path) as archive:
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                doc = fromstring(archive.read(name))
                assert doc.findtext("Summary") == body
                assert doc.findtext("Notes").startswith(title)
        async with sec_db() as db:
            saved = await db.get(Issue, iid)
            assert (saved.title, saved.description, saved.notes) == (title, body, title)
            assert (await inspect_issue_sync(db, iid)).preview.unchanged


@pytest.mark.parametrize(
    ("case", "suffix", "embedded", "safe"),
    [
        ("exact", "\n\nLEGACY #281", SUMMARY, True),
        (
            "formatted",
            "\n\nLEGACY #282",
            "OUT OF CONTROL!The crew\u2019s here\u2026or are they?",
            True,
        ),
        ("locked", "\n\nLEGACY #283", SUMMARY, False),
        ("protected_blank", "\n\nLEGACY #283", SUMMARY, False),
        ("primary", "\n\nLEGACY #281", SUMMARY, False),
        ("unmanaged", "\n\nLEGACY #281", SUMMARY, False),
        ("conflict", "\n\nLEGACY #284", SUMMARY, False),
        ("same", "\n\nLEGACY #285", SUMMARY, True),
        ("competing", "\n\nLEGACY #281", SUMMARY + "\n\nLEGACY #282", False),
        ("extra", "\n\nLEGACY #281\n\nAfterword", SUMMARY, False),
        ("repeated", "\n\nLEGACY #281\n\nLEGACY #282", SUMMARY, False),
        ("inline", " LEGACY #281", SUMMARY, False),
        ("different", "\n\nLEGACY #281", SUMMARY.replace("crew", "gang"), False),
        ("unidentified", "\n\nLEGACY #281", SUMMARY, False),
    ],
)
async def test_legacy_summary_number_is_a_suggestion_not_a_write(
    sec_db, tmp_path, case, suffix, embedded, safe
):
    header = HEADER if case != "unidentified" else "<Series>Example</Series>"
    xml = f"{header}<Summary>{embedded}</Summary>"
    saved = {"conflict": "777", "same": "285"}.get(case)
    async with legacy_copy(
        sec_db,
        tmp_path,
        count=2,
        provisional=False,
        credits=xml,
        number="281" if case == "primary" else "50-X",
    ) as (path, _, iid):
        async with sec_db.begin() as db:
            issue = await db.get(Issue, iid)
            issue.description = SUMMARY + suffix
            issue.alternative_number = saved
            await db.flush()
            if case != "unmanaged":
                await baseline(
                    db,
                    iid,
                    locg=case != "locked",
                    locked=case == "locked",
                    protected_number=case == "protected_blank",
                )
        async with sec_db() as db:
            auto = await prepare_file_metadata(db, iid, automatic_pair=True)
            editor = await inspect_issue_sync(db, iid)
            library = library_read(await issue_editor_state(db, iid))
        assert (pair_review_reason(auto) is None) == safe
        assert any(c.key == "issue.description" for c in editor.preview.conflicts) != safe
        # The offer comes from the verified library Summary, not from either file.
        offer = case in {"exact", "formatted", "different", "unidentified", "competing"}
        assert library.summary_legacy_number == (suffix.split("#")[-1] if offer else None)
        if safe:
            await sync(sec_db, iid, auto)
            with ZipFile(path) as archive:
                for name in ("ComicInfo.xml", "MetronInfo.xml"):
                    doc = fromstring(archive.read(name))
                    assert doc.findtext("Summary") == SUMMARY + suffix
                    # A Summary correction isn't an explicit number edit.
                    assert doc.find("AlternativeNumber") is None
            async with sec_db() as db:
                issue = await db.get(Issue, iid)
                assert issue.description == SUMMARY + suffix
                assert issue.alternative_number == saved and issue.legacy_number is None


async def test_chosen_legacy_number_preserves_synopsis_and_both_primary_numbers(sec_db, tmp_path):
    xml = f"{HEADER}<Summary>{SUMMARY}</Summary>"
    full = SUMMARY + "\n\nLEGACY #281"
    async with legacy_copy(sec_db, tmp_path, count=2, provisional=False, credits=xml) as (
        path,
        _,
        iid,
    ):
        async with sec_db.begin() as db:
            (await db.get(Issue, iid)).description = full
            await db.flush()
            await baseline(db, iid)
        async with sec_db() as db:
            state = await issue_editor_state(db, iid)
            member = state.issues[0]
            assert restores_library_summary(member, SUMMARY, full, "281")
            assert not restores_library_summary(member, SUMMARY, full, "282")
            assert not restores_library_summary(member, full, "Different.", None)
            library = library_read(state)
            assert library.summary_legacy_number == "281"
            draft = ManagedIssueReview.model_validate(
                {
                    "library_revision": library.revision,
                    "edits": {
                        "alternative_number": {
                            "source": "custom",
                            "value": library.summary_legacy_number,
                            "protect": False,
                        }
                    },
                }
            )
            competing = draft.model_copy(deep=True)
            competing.edits["alternative_number"].value = "282"
            conflict = await prepare_file_metadata(db, iid, editor=competing)
            assert any(c.key == "issue.description" for c in conflict.preview.conflicts)
            plan = await prepare_file_metadata(db, iid, editor=draft)
            assert plan.preview.ready
        await write_file_metadata(
            sec_db,
            iid,
            plan.preview.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=draft,
        )
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Summary") == mi.findtext("Summary") == full
            assert ci.findtext("Number") == mi.findtext("Number") == "50-X"
            assert ci.find("AlternateNumber") is None
            assert mi.findtext("AlternativeNumber") == "281"
        async with sec_db() as db:
            saved = library_read(await issue_editor_state(db, iid))
            assert saved.values["alternative_number"] == "281"
            assert saved.values["description"] == full
            assert saved.summary_legacy_number is None


def test_verified_typography_does_not_equate_ranges_or_move_breaks():
    assert restores_summary(
        "The \u2018hero\u2019: Award- and prize-winning.",
        "The 'hero': Award\u2013 and prize\u2013winning.",
    )
    assert not restores_summary("Ages 8-10", "Ages 8\u201310")
    assert not restores_summary("One.\n\nTwo. Three.", "One. Two.\n\nThree.")
    assert not restores_summary("Go!\n\nThere!\n\nLEGACY #281", "Go!There!")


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
