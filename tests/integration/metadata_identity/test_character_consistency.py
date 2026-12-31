"""A saved name belongs to the issue. Only a current relationship supplies IDs and roles."""

import csv
import json
from uuid import uuid4
from zipfile import ZipFile

from defusedxml import ElementTree
from sqlalchemy import update

from pullbox.models import LibraryCharacter
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.services import character_issues, character_presentation
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.services.metadata_issue_collection import save_issue_catalog
from pullbox.services.metadata_series_refresh import refresh_series_from_sources
from pullbox.utilities.executors.export_library import export_records_csv, export_records_json
from pullbox.utilities.export_catalog import export_records
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_character_reconciliation import pair
from tests.integration.metadata_identity.test_issue_character_editor import edit, seed_cast
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import (
    RefreshAdapter,
    refresh_registry,
    seed,
)
from tests.unit.test_metadata_source_reads import issue_row


async def test_profiles_keep_saved_order_and_lose_only_stale_identity(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    names = ["Local", "Hero, Jr."]
    async with factory.begin() as db:
        pid = (await seed_cast(db))["Hero"]
        view = await read_issue_library(db, 1)
        await save_issue_library(db, 1, edit(view, names, {"Hero, Jr.": pid, "Local": None}))
    async with factory.begin() as db:
        _, saved = await character_issues.linked_issues(db, pid, limit=1, offset=0, library=True)
        assert saved.total == 1
        assert saved.items[0].saved_names == ["Hero, Jr."]
        _, observed = await character_issues.linked_issues(db, pid, limit=10, offset=0)
        assert observed.total == 2
        assert all("saved_names" not in row.model_dump() for row in observed.items)
        assert (await db.get(LibraryCharacter, pid)).name == "Hero"
        fields = ["characters", "character_profiles"]
        expected = [
            {"name": "Local", "roles": []},
            {"name": "Hero, Jr.", "profile_id": pid, "roles": ["Main"]},
        ]
        rows = await export_records(db, fields, "issues")
        assert rows == [
            {"characters": names, "character_profiles": expected},
            {"characters": [], "character_profiles": []},
        ]
        flat, nested = tmp_path / "cast.csv", tmp_path / "cast.json"
        export_records_csv(rows, fields, flat)
        export_records_json(rows, fields, nested)
        with flat.open(encoding="utf-8-sig", newline="") as stream:
            assert [
                {k: json.loads(v) for k, v in r.items()} for r in csv.DictReader(stream)
            ] == rows
        assert json.loads(nested.read_text()) == rows

        await db.execute(
            update(LibraryCharacter).where(LibraryCharacter.id == pid).values(universe_id="other")
        )
        stale = (await export_records(db, fields, "issues"))[0]
        assert stale == {
            "characters": names,
            "character_profiles": [{"name": n, "roles": []} for n in names],
        }
        assert (await read_issue_library(db, 1)).character_options.stale == ("Hero, Jr.",)
        _, saved = await character_issues.linked_issues(db, pid, limit=1, offset=0, library=True)
        assert not saved.items


async def test_multiple_providers_share_one_saved_profile_and_main_roles(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        pid = await pair(db)
        group, saved = await character_issues.linked_issues(
            db, pid, limit=1, offset=0, library=True
        )
        (row,) = saved.items
        assert row.appearance_count == 1 and row.saved_names == ["Hero"]
        assert row.roles == ["Main", "featured"]
        chip = next(c for c in await character_presentation.library_cast(db, 1) if not c.additional)
        assert chip.id == group[0].id
        rows = await export_records(db, ["character_profiles"], "issues")
        assert rows[0] == {
            "character_profiles": [{"name": "Hero", "profile_id": chip.id, "roles": row.roles}]
        }
        assert rows[1:] == [{"character_profiles": []}, {"character_profiles": []}]


async def test_saved_alias_survives_same_profile_refresh(identity_probe_db):
    _, factory, _ = identity_probe_db
    sid, iid, bundle = await seed(factory)
    profile = bundle.issues[0]
    profile.list_choices = {"characters": ("Published",)}
    profile.resource_ids = {"characters": ("778",)}
    async with factory.begin() as db:
        await save_issue_catalog(db, iid, [profile])
        view = await read_issue_library(db, iid)
        (person,) = view.character_options.profiles
        await save_issue_library(db, iid, edit(view, ["Alias"], {"Alias": person.id}))
    async with factory() as db:
        assert await refresh_series_from_sources(
            db, sid, registry=refresh_registry(RefreshAdapter(bundle))
        )
        await db.commit()
    async with factory() as db:
        after = await read_issue_library(db, iid)
        assert after.values["characters"] == "Alias"
        assert after.character_options.assigned == {"Alias": person.id}
        assert await export_records(db, ["character_profiles"], "owned") == [
            {"character_profiles": [{"name": "Alias", "roles": [], "profile_id": person.id}]}
        ]


async def test_paired_xml_contains_names_not_local_ids(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        async with factory.begin() as db:
            profile = issue_row(external_id="42", series_external_id="12")
            profile.list_choices = {"characters": ("Published",)}
            profile.resource_ids = {"characters": ("778",)}
            await save_issue_catalog(db, iid, [profile])
            view = await read_issue_library(db, iid)
            (person,) = view.character_options.profiles
            names = ["Hero, Jr.", "Local"]
            links = {"Hero, Jr.": person.id, "Local": None}
            review = ManagedIssueReview.model_validate(edit(view, names, links).model_dump())
            preview = (await prepare_file_metadata(db, iid, editor=review)).preview
            assert preview.ready
        assert (
            await write_file_metadata(
                factory,
                iid,
                preview.review_key,
                uuid4(),
                limit=1000000,
                check_control=no_control,
                progress=no_progress,
                editor=review,
            )
            == "written"
        )
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = ElementTree.fromstring(archive.read("ComicInfo.xml"))
            assert next(csv.reader([ci.findtext("Characters")], skipinitialspace=True)) == names
            mi = ElementTree.fromstring(archive.read("MetronInfo.xml"))
            assert [(n.text, n.get("id")) for n in mi.findall("Characters/Character")] == [
                (name, None) for name in names
            ]
        async with factory() as db:
            assert (await read_issue_library(db, iid)).character_options.assigned == links
            (row,) = await export_records(db, ["character_profiles", "characters"], "files")
            assert row["characters"] == names
            assert row["character_profiles"] == [
                {"name": "Hero, Jr.", "roles": [], "profile_id": person.id},
                {"name": "Local", "roles": []},
            ]
