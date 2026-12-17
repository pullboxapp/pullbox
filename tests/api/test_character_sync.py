"""Only the saved issue roster may fill appearance gaps in managed archives."""

from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.models import LibraryFile
from pullbox.models.config import SystemConfig
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.schemas.metadata_issue_universes import IssueUniverseEntry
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
WORLDS = (IssueUniverseEntry(name="Earth", designation="001"), IssueUniverseEntry(name="Elsewhere"))


async def save_roster(factory, plan, provider, field="characters", *, legacy_world=False):
    issue = plan.issue
    iid = plan.target.binding.metadata.issues[0].local_id
    ids = ("21", "37", "81") if provider in {"metron_api", "comicvine_api", "gcd_local"} else ()
    origin = FieldOrigin(
        field=field,
        domain=field_domain(issue.entity_kind, field),
        provider_managed=True,
        copied_from=provider,
        observed_at=datetime.now(UTC),
        resource_ids=ids if field != "universes" else (),
    )
    snapshot = issue.model_copy(
        update={
            "values": issue.values.model_copy(
                update={field: WORLDS if field == "universes" else NAMES}
            ),
            "origins": (*issue.origins, origin),
        }
    )
    if legacy_world:
        legacy = FieldOrigin(
            field="universes",
            domain=field_domain(issue.entity_kind, "universes"),
            provider_managed=True,
            copied_from="locg",
            observed_at=origin.observed_at,
        )
        snapshot = snapshot.model_copy(
            update={
                "values": snapshot.values.model_copy(update={"universes": WORLDS}),
                "origins": (*snapshot.origins, legacy),
            }
        )
    async with factory.begin() as db:
        await db.merge(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        await save_metadata_baselines(db, [MetadataBaselineWrite(iid, snapshot)])
    return iid, origin


def assert_roster(archive, field):
    tag = field.capitalize()
    ci = fromstring(archive.read("ComicInfo.xml"))
    mi = fromstring(archive.read("MetronInfo.xml"))
    nodes = mi.findall(f"{tag}/{tag[:-1]}")
    if field == "universes":
        assert ci.find(tag) is None
        assert [(n.findtext("Name"), n.findtext("Designation")) for n in nodes] == [
            (e.name, e.designation) for e in WORLDS
        ]
    else:
        assert ci.findtext(tag) == ", ".join(NAMES)
        assert tuple(n.text for n in nodes) == NAMES
    return nodes


@pytest.mark.parametrize("fresh", [True, False])
@pytest.mark.parametrize(
    "field,legacy_world",
    [
        ("characters", False),
        ("teams", False),
        ("locations", False),
        ("universes", False),
        ("locations", True),
    ],
)
async def test_issue_refresh_syncs_new_and_previously_saved_names(
    sec_db, tmp_path, refresh_issue, queue, fresh, field, legacy_world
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
        await save_roster(
            sec_db,
            plan,
            "locg" if field == "characters" else "metron_api",
            field,
            legacy_world=legacy_world,
        )
        async with sec_db() as db:
            manual = await prepare_file_metadata(db, iid, propagation_fields=frozenset({"title"}))
            assert manual.preview.unchanged
            if fresh:
                assert await queue_issue_refresh(db, queue, "test", iid, before) == "queued"
        if not fresh:
            assert await refresh_issue(iid) == "queued"
        await queue.dispatch_next()
        with ZipFile(path) as archive:
            assert_roster(archive, field)
            if legacy_world:
                assert fromstring(archive.read("MetronInfo.xml")).find("Universes") is None
        assert await refresh_issue(iid) == "current"


@pytest.mark.parametrize(
    ("field", "provider", "existing"),
    [
        ("teams", "comicvine_api", "missing-document"),
        ("teams", "metron_api", "ci"),
        ("teams", "gcd_local", "mi"),
        ("locations", "comicvine_api", "mi"),
        ("locations", "metron_api", "ci"),
        ("universes", "gcd_local", "missing-document"),
        ("universes", "metron_api", "neither"),
    ],
)
async def test_series_sync_projects_only_matching_appearances(
    sec_db, tmp_path, refresh, field, provider, existing
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        if existing != "missing-document":
            tag = field.capitalize()
            labels = "".join(
                f'<{tag[:-1]} id="{i}">{n}</{tag[:-1]}>' for i, n in enumerate(NAMES, 1)
            )
            await source(
                sec_db,
                plan,
                path,
                "",
                "",
                ci_extra=f"<{tag}>{', '.join(NAMES)}</{tag}>" if existing == "ci" else "",
                mi_extra=f"<{tag}>{labels}</{tag}>" if existing == "mi" else "",
                series_extra="<StartYear>1992</StartYear>",
            )
        iid, origin = await save_roster(sec_db, plan, provider, field)
        result = await refresh(sid)
        assert result["counts"] == {"written": 1}, result["targets"]
        with ZipFile(path) as archive:
            nodes = assert_roster(archive, field)
            assert [n.get("id") for n in nodes] == (
                ["1", "2", "3"] if existing == "mi" else [None] * len(nodes)
            )
            assert archive.read("page.jpg") == b"page bytes"
        async with sec_db() as db:
            assert origin in (await issue_editor_state(db, iid)).issues[0].baseline.origins
        saved = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert (path.read_bytes(), path.stat().st_mtime_ns) == saved


@pytest.mark.parametrize("field", ["teams", "locations", "universes"])
async def test_disagreement_blocks_automatic_sync_even_when_both_files_agree(
    sec_db, tmp_path, refresh, field
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        tag = field.capitalize()
        value = (
            "<Name>Earth</Name><Designation>1</Designation>" if field == "universes" else "Other"
        )
        await source(
            sec_db,
            plan,
            path,
            "",
            "",
            ci_extra="" if field == "universes" else f"<{tag}>Other</{tag}>",
            mi_extra=f'<{tag}><{tag[:-1]} id="31">{value}</{tag[:-1]}></{tag}>',
        )
        iid, _ = await save_roster(sec_db, plan, "metron_api", field)
        original = path.read_bytes()
        async with sec_db() as db:
            view = await inspect_issue_sync(db, iid)
            assert not view.preview.ready
            assert [c.key for c in view.preview.conflicts].count(f"xml.{tag}") == 1
            choice = ManagedIssueReview.model_validate(
                {
                    "library_revision": issue_library_revision(await issue_editor_state(db, iid)),
                    "file_revision": view.preview.editor_file_revision,
                    "edits": {field: {"source": "library", "protect": False}},
                }
            )
            assert (await prepare_file_metadata(db, iid, editor=choice)).preview.ready
        assert (await refresh(plan.target.binding.metadata.series.local_id))["counts"] == {
            "attention": 1
        }
        assert path.read_bytes() == original


async def test_legacy_locg_world_is_preserved_but_not_automatically_published(
    sec_db, tmp_path, refresh
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid, origin = await save_roster(sec_db, plan, "locg", "universes")
        sid = plan.target.binding.metadata.series.local_id
        assert (await refresh(sid))["counts"] == {"written": 1}
        assert (await refresh(sid))["counts"] == {"current": 1}
        async with sec_db() as db:
            item = (await issue_editor_state(db, iid)).issues[0]
            assert item.values.universes == WORLDS and origin in item.baseline.origins
        with ZipFile(path) as archive:
            assert fromstring(archive.read("MetronInfo.xml")).find("Universes") is None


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
