"""Only the saved issue roster may fill character gaps in managed archives."""

from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.models import LibraryFile
from pullbox.models.config import SystemConfig
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.schemas.metadata_snapshot import FieldOrigin, field_domain
from pullbox.services.issue_file_metadata import prepare_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.issue_metadata_editor import issue_library_revision
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_sync import inspect_issue_sync, queue_issue_refresh
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_automatic_metadata_sync import refresh_issue as refresh_issue
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_tag_editor import source

pytest_plugins = ["conftest_security"]
NAMES = ("Superman", "Jo\u00e3o", "Lois Lane")


async def save_roster(factory, plan, provider):
    issue = plan.issue
    iid = plan.target.binding.metadata.issues[0].local_id
    ids = ("21", "37", "81") if provider in {"metron_api", "comicvine_api", "gcd_local"} else ()
    origin = FieldOrigin(
        field="characters",
        domain=field_domain(issue.entity_kind, "characters"),
        provider_managed=True,
        copied_from=provider,
        observed_at=datetime.now(UTC),
        resource_ids=ids,
    )
    snapshot = issue.model_copy(
        update={
            "values": issue.values.model_copy(update={"characters": NAMES}),
            "origins": (*issue.origins, origin),
        }
    )
    async with factory.begin() as db:
        await db.merge(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        await save_metadata_baselines(db, [MetadataBaselineWrite(iid, snapshot)])
    return iid, origin


@pytest.mark.parametrize("fresh", [True, False])
async def test_issue_refresh_syncs_new_and_previously_saved_names(
    sec_db, tmp_path, refresh_issue, queue, fresh
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        path.write_bytes(staged.path.read_bytes())
        async with sec_db.begin() as db:
            row = await db.get(LibraryFile, plan.target.binding.library_file_id)
            row.file_size = path.stat().st_size
            row.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            db.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        async with sec_db() as db:
            before = await inspect_issue_sync(db, iid)
            assert before.preview.unchanged, before.preview.changes
        await save_roster(sec_db, plan, "locg")
        async with sec_db() as db:
            manual = await prepare_file_metadata(db, iid, propagation_fields=frozenset({"title"}))
            assert manual.preview.unchanged
            if fresh:
                assert await queue_issue_refresh(db, queue, "test", iid, before) == "queued"
        if not fresh:
            assert await refresh_issue(iid) == "queued"
        await queue.dispatch_next()
        with ZipFile(path) as archive:
            assert fromstring(archive.read("ComicInfo.xml")).findtext("Characters") == ", ".join(
                NAMES
            )
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert tuple(n.text for n in mi.findall("Characters/Character")) == NAMES
        assert await refresh_issue(iid) == "current"


@pytest.mark.parametrize(
    ("provider", "existing"),
    [
        ("locg", "missing-document"),
        ("metron_api", "neither"),
        ("comicvine_api", "comicinfo"),
        ("gcd_local", "metroninfo"),
        ("gcd_api_v2", "neither"),
        ("comicvine_local", "neither"),
    ],
)
async def test_refresh_fills_saved_characters_once(sec_db, tmp_path, refresh, provider, existing):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        if existing != "missing-document":
            ci = f"<Characters>{', '.join(NAMES)}</Characters>" if existing == "comicinfo" else ""
            mi = ""
            if existing == "metroninfo":
                nodes = "".join(
                    f'<Character id="{i}">{name}</Character>' for i, name in enumerate(NAMES, 1)
                )
                mi = f"<Characters>{nodes}</Characters>"
            await source(
                sec_db,
                plan,
                path,
                "",
                "",
                ci_extra=ci,
                mi_extra=mi,
                series_extra="<StartYear>1992</StartYear>",
            )
        iid, origin = await save_roster(sec_db, plan, provider)
        async with sec_db() as db:
            opened = await inspect_issue_sync(db, iid)
            assert not opened.preview.conflicts
            assert any("Characters" in c.field for c in opened.preview.changes)
        result = await refresh(sid)
        assert result["counts"] == {"written": 1}, result["targets"]
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Characters") == ", ".join(NAMES)
            nodes = mi.findall("Characters/Character")
            assert tuple(node.text for node in nodes) == NAMES
            ids = ["1", "2", "3"] if existing == "metroninfo" else [None] * 3
            assert [node.get("id") for node in nodes] == ids
        async with sec_db() as db:
            state = (await issue_editor_state(db, iid)).issues[0]
            assert state.values.characters == NAMES
            assert origin in state.baseline.origins
        saved = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert (path.read_bytes(), path.stat().st_mtime_ns) == saved


@pytest.mark.parametrize("other", ["", "<Characters><Character>Sol</Character></Characters>"])
async def test_different_saved_characters_require_review(sec_db, tmp_path, refresh, other):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        await source(
            sec_db, plan, path, "", "", ci_extra="<Characters>Sol</Characters>", mi_extra=other
        )
        iid, _ = await save_roster(sec_db, plan, "metron_api")
        before = path.read_bytes(), path.stat().st_mtime_ns
        async with sec_db() as db:
            opened = await inspect_issue_sync(db, iid)
            assert not opened.preview.ready
            assert any(c.key == "xml.Characters" for c in opened.preview.conflicts)
            review = ManagedIssueReview.model_validate(
                {
                    "library_revision": issue_library_revision(await issue_editor_state(db, iid)),
                    "file_revision": opened.preview.editor_file_revision,
                    "edits": {"characters": {"source": "library", "protect": False}},
                }
            )
            chosen = await prepare_file_metadata(db, iid, editor=review)
            assert chosen.preview.ready and not chosen.preview.conflicts
            assert any(
                c.field == "ComicInfo/Characters[1]" and c.after == ", ".join(NAMES)
                for c in chosen.preview.changes
            )
        assert (await refresh(sid))["counts"] == {"attention": 1}
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before


async def test_gap_fill_does_not_replace_newer_file(sec_db, tmp_path, refresh_issue, queue):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid, _ = await save_roster(sec_db, plan, "locg")
        assert await refresh_issue(iid) == "queued"
        with ZipFile(path, "a") as archive:
            archive.writestr("page2.jpg", b"another page")
        changed = path.read_bytes(), path.stat().st_mtime_ns
        await queue.dispatch_next()
        assert (path.read_bytes(), path.stat().st_mtime_ns) == changed
