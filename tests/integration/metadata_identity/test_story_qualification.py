"""Qualify issue story selections separately from the provider's content index."""

from hashlib import sha256
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.services import issue_file_metadata
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.issue_library_editor import issue_editor_state, save_issue_library
from pullbox.services.issue_metadata_editor import IssueMetadataEditError
from pullbox.services.issue_unlink_library import apply_unlink, project_unlink
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    save_metadata_baselines,
    verified_baseline_identities,
)
from pullbox.services.metadata_issue_contents import save_index
from pullbox.services.story_reconciliation import reconcile_content
from pullbox.utilities.export_catalog import export_records
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_content_completeness import contents
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_issue_tag_editor import source
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_story_genre_inheritance import entry


@pytest.mark.parametrize("selection", ["provider", "custom", "clear"])
async def test_reconcile_and_unlink_keep_other_indexes_and_explicit_choices(
    identity_probe_db, tmp_path, selection
):
    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    claim = dict(
        identity_namespace="locg", verification_state="verified", evidence_kind="user_selection"
    )
    types = (
        ("Story", "Opening, Part I", "story"),
        ("Story Excerpt", "Next month", "preview"),
        ("Text Story", "Interlude", "supplement"),
        ("Story (Recolor / Remaster)", "Untitled", "story"),
        ("Unknown", None, "unclassified"),
    )
    locg = tuple(
        entry(pos, (), kind).model_copy(update={"title": title})
        for pos, (kind, title, _) in enumerate(types, 1)
    )
    async with factory.begin() as db:
        state = await issue_editor_state(db, iid)
        db.add(SeriesExternalIdentity(series_id=state.series.local_id, external_id="33", **claim))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="77", **claim))
        await db.flush()
        refs = await verified_baseline_identities(db, MetadataEntityKind.ISSUE, [iid])
        member = state.issues[0]
        linked = member.baseline.model_copy(update={"identities": tuple(refs[iid])})
        await save_metadata_baselines(
            db, [MetadataBaselineWrite(iid, linked, member.baseline_revision)]
        )
        assert await save_index(db, iid, "gcd_local", "9000", "2999", contents(tmp_path / "gcd.db"))
        assert await save_index(db, iid, "locg", "77", "33", locg[:1], missing_only=True)
        assert await save_index(db, iid, "locg", "77", "33", locg, missing_only=True)

    async def exported():
        async with factory() as db:
            (record,) = await export_records(db, ["story_titles", "stories"], "issues")
            return record

    async with factory.begin() as db:
        initial = (await reconcile_content(db, [iid])).title_lists
        assert initial == (iid,)
    first = await exported()
    assert first["story_titles"] == ["Opening, Part I", "Untitled"]
    assert [
        (r["type"], r["title"], r["kind"]) for r in first["stories"] if r["source"] == "locg"
    ] == list(types)
    gcd = [r for r in first["stories"] if r["source"] == "gcd_local"]
    assert any(r["credits"] for r in gcd)
    picked = ["My title", "Opening, Part I"] if selection == "custom" else []
    if selection != "provider":
        before = await read(factory, iid)
        edit = {"source": selection, "protect": True}
        if picked:
            edit["value"] = "\n".join(picked)
        async with factory.begin() as db:
            await save_issue_library(db, iid, review(before, story_titles=edit))
    async with factory.begin() as db:
        assert not (await reconcile_content(db, [iid])).title_lists
    kept = await exported()
    assert kept["stories"] == first["stories"]
    assert kept["story_titles"] == (first["story_titles"] if selection == "provider" else picked)
    async with factory.begin() as db:
        state = await issue_editor_state(db, iid)
        link = next(r for r in state.issues[0].identities if r.namespace == "locg")
        intent, after = await project_unlink(db, state, link, 1)
        assert len(intent.stories) == len(types)
        await apply_unlink(db, state, intent, after)
    assert await exported() == {"stories": gcd, "story_titles": picked}
    reopened = await read(factory, iid)
    assert ("story_titles" in reopened.protected_fields) == (selection != "provider")


async def story_preview(factory, iid):
    view = await read(factory, iid)
    edit = ManagedIssueReview.model_validate(
        review(
            view, story_titles=dict(source="custom", value="Finale\nOpening, Part I", protect=True)
        ).model_dump()
    )
    async with factory() as db:
        opened = ManagedIssueReview(library_revision=view.revision)
        initial = (await issue_file_metadata.prepare_file_metadata(db, iid, editor=opened)).preview
        assert initial.editor_file_revision
        edit = edit.model_copy(update={"file_revision": initial.editor_file_revision})
        preview = (await issue_file_metadata.prepare_file_metadata(db, iid, editor=edit)).preview
        assert preview.ready
        return edit, preview.review_key


async def publish(factory, iid, edit, key, operation):
    await issue_file_metadata.write_file_metadata(
        factory,
        iid,
        key,
        operation,
        limit=1000000,
        editor=edit,
        check_control=no_control,
        progress=no_progress,
    )


@pytest.mark.parametrize("changed", ["story_id", "saved_list"])
async def test_story_approval_does_not_follow_changed_evidence(
    identity_probe_db, tmp_path, changed
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id

        async def replace(identifier):
            await source(
                factory,
                plan,
                path,
                "",
                "",
                mi_extra=(
                    f'<Stories><Story id="{identifier}">Finale</Story><Story>Old</Story></Stories>'
                ),
            )

        await replace("15")
        edit, key = await story_preview(factory, iid)
        if changed == "story_id":
            await replace("16")
            error = pytest.raises(ArchivePublicationError, match="approval_changed")
        else:
            original = await read(factory, iid)
            async with factory.begin() as db:
                other = review(
                    original, story_titles=dict(source="custom", protect=True, value="New")
                )
                await save_issue_library(db, iid, other)
            error = pytest.raises(IssueMetadataEditError, match="issue changed")
        latest = await read(factory, iid)
        unchanged = path.read_bytes(), path.stat().st_mtime_ns
        with error:
            await publish(factory, iid, edit, key, uuid4())
        assert (path.read_bytes(), path.stat().st_mtime_ns) == unchanged
        assert (await read(factory, iid)).revision == latest.revision


async def test_interrupted_story_write_recovers_order_and_ids_only_once(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            mi_extra='<Stories><Story id="12">Old</Story><Story id="15">Finale</Story></Stories>'
            '<Reprints><Reprint id="90">Another book</Reprint></Reprints>',
        )
        edit, key = await story_preview(factory, iid)
        operation = uuid4()

        async def interrupt(*args):
            raise OSError("interrupted after publication")

        with monkeypatch.context() as stop:
            stop.setattr(issue_file_metadata, "finalize_archive_publication", interrupt)
            with pytest.raises(OSError, match="interrupted after publication"):
                await publish(factory, iid, edit, key, operation)
        assert not (await read(factory, iid)).values["story_titles"]
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.find("Title") is None and ci.find("Stories") is None
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert [(n.text, n.get("id")) for n in mi.findall("Stories/Story")] == [
                ("Finale", "15"),
                ("Opening, Part I", None),
            ]
            assert mi.find("Reprints/Reprint").get("id") == "90"
        fingerprint = sha256(path.read_bytes()).digest(), path.stat().st_mtime_ns
        revision = None
        for _ in range(2):
            state = await issue_file_metadata.recover_file_metadata(factory, operation)
            assert state == issue_file_metadata.PublicationState.FINALIZED
            assert (sha256(path.read_bytes()).digest(), path.stat().st_mtime_ns) == fingerprint
            saved = await read(factory, iid)
            assert saved.values["story_titles"] == "Finale\nOpening, Part I"
            assert "story_titles" in saved.protected_fields
            assert revision is None or revision == saved.revision
            revision = saved.revision
            async with factory() as db:
                assert await export_records(db, ["story_titles", "stories"], "files") == [
                    {"story_titles": ["Finale", "Opening, Part I"], "stories": []}
                ]
