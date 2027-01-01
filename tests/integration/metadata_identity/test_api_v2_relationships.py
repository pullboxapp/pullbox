"""Read the same verified library relationships in both directions with a scoped key."""

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select, update

from pullbox.core.api_keys import ApiScope
from pullbox.models import (
    Issue,
    IssueContent,
    IssueCoverListing,
    IssueCreator,
    LibraryCharacter,
    LibraryFile,
    LibraryRoot,
    Series,
)
from pullbox.models.content_attribution import ContentCredit
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.series import SeriesType
from pullbox.providers.metadata.locg import CatalogIssue, CatalogSelection, Publication, SeriesHit
from pullbox.schemas.metadata_issue_universes import universe_choices
from pullbox.services import file_variants
from pullbox.services.auth_service import AuthService
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.services.locg_series_add import record_edition_identity
from pullbox.services.metadata_issue_contents import save_index
from pullbox.services.variant_registry import synchronize
from tests.integration.metadata_identity.test_character_reconciliation import entry, pair
from tests.integration.metadata_identity.test_creator_billing_consistency import (
    saved_byline,  # noqa: F401
)
from tests.integration.metadata_identity.test_issue_character_editor import edit, seed_cast
from tests.integration.metadata_identity.test_issue_subject_editor import review
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import seed
from tests.integration.metadata_identity.test_subject_registry import picked
from tests.integration.metadata_identity.test_variant_artwork import linked  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest_plugins = ["conftest_security"]

API = "/api/v2"
COLLECTIONS = ("creators", "characters", "subjects", "contents", "variants", "ownership")


@pytest.fixture
def sec_db(identity_probe_db):
    return identity_probe_db[1]


@pytest.fixture
async def reader(sec_db, sec_user, unauthenticated_client):
    async with sec_db.begin() as db:
        key, _ = await AuthService.generate_api_key(
            db, sec_user.id, "reader", scopes=[ApiScope.READ]
        )
    unauthenticated_client.headers["X-API-Key"] = key
    return unauthenticated_client


async def get(client, path, status=200):
    response = await client.get(API + path)
    assert response.status_code == status, response.text[:240]
    for private in (
        "file_path",
        "file_hash",
        "source_signature",
        "placement",
        "/api/v1/",
        "private.cbz",
    ):
        assert private not in response.text
    return response.json()


async def test_access_and_contract(reader, sec_app, sec_db, sec_user):
    paths = sec_app.openapi()["paths"]
    operations = (await get(reader, "/capabilities"))["operations"]
    templates = ["/issues/{issue_id}/" + name for name in COLLECTIONS]
    for resource, key in (
        ("creators", "profile_id"),
        ("characters", "character_id"),
        ("subjects", "subject_id"),
    ):
        path = f"/{resource}/{{{key}}}"
        templates.extend([path, path + "/issues"])
    async with sec_db.begin() as db:
        other, _ = await AuthService.generate_api_key(
            db, sec_user.id, "write", scopes=[ApiScope.METADATA]
        )
    for template in templates:
        url = API + template
        assert f"GET {url}" in operations
        assert paths[url]["get"]["x-required-scopes"] == ["read"]
        path = template.format(issue_id=42, profile_id=42, character_id=42, subject_id=42)
        await get(reader, path, 404)
        denied = await reader.get(API + path, headers={"X-API-Key": other})
        assert denied.status_code == 403
    for query in ("?limit=201", "?offset=-1", "?refresh=true", "?kind=other"):
        await get(reader, "/issues/42/contents" + query, 422)


async def test_creator_roles_follow_saved_bylines(reader, saved_byline):  # noqa: F811
    _, pid = saved_byline
    page = await get(reader, "/issues/1/creators")
    assert page["total"] == 2
    (billing,) = [row for row in page["items"] if row["profile_id"]]
    assert billing["profile_id"] == pid
    assert {(c["credited_as"], c["role"], c["scope"]) for c in billing["credits"]} == {
        ("Ink, A.", "penciller", "issue"),
        ("Ink, A.", "inker", "issue"),
        ("Cover Alias", "cover artist", "cover"),
    }
    (local,) = [row for row in page["items"] if not row["profile_id"]]
    assert local["credits"][0]["credited_as"] == "Local"
    person = await get(reader, f"/creators/{pid}")
    assert person["name"] == "Profile Name" and person["identities"][0]["external_id"] == "71"
    issues = await get(reader, f"/creators/{pid}/issues?role=Penciler")
    assert issues["total"] == 1 and issues["items"][0]["number"] == "1"
    assert not (await get(reader, f"/creators/{pid}/issues?role=artist"))["items"]


async def test_invalid_legacy_credit_requires_review_in_both_directions(
    reader,
    sec_db,
    saved_byline,  # noqa: F811
):
    _, pid = saved_byline
    async with sec_db.begin() as db:
        await db.execute(
            update(IssueCreator).where(IssueCreator.issue_id == 1).values(role="private,,writer")
        )
    for path in ("/issues/1/creators", f"/creators/{pid}/issues"):
        error = await get(reader, path, 409)
        assert error["error"]["code"] == "METADATA_CONFLICT"
        assert "private" not in str(error)


async def test_consolidated_character_uses_library_counts(reader, sec_db):
    async with sec_db.begin() as db:
        pid = await pair(db)
    (hero,) = (await get(reader, "/issues/1/characters"))["items"]
    assert hero["name"] == "Hero" and hero["roles"] == ["Main", "featured"]
    profile = await get(reader, f"/characters/{pid}")
    assert profile["id"] == hero["profile_id"]
    assert {i["provider"] for i in profile["identities"]} == {"gcd", "locg"}
    assert {i["source"] for i in profile["identities"]} == {"gcd_local", "locg"}
    issues = await get(reader, f"/characters/{pid}/issues")
    assert issues["total"] == 1
    assert issues["items"][0]["appearance_count"] == 1
    assert issues["items"][0]["saved_names"] == ["Hero"]
    contents = await get(reader, "/issues/1/contents?kind=story")
    assert {c["source"] for c in contents["items"]} == {"locg", "gcd_local"}
    assert all(len(c["credits"]) == 3 for c in contents["items"])
    assert all(c["profile_id"] for e in contents["items"] for c in e["credits"])


async def test_standalone_edition_requires_current_parent_and_child(reader, sec_db, sec_user):
    async with sec_db.begin() as db:
        series = Series(
            title="Example",
            sort_title="Example",
            year_start=2020,
            issue_count=1,
            series_type=SeriesType.TPB,
        )
        db.add(series)
        await db.flush()
        issue = Issue(series_id=series.id, issue_number=1, issue_number_text="1")
        db.add(issue)
        await db.flush()
        selection = CatalogSelection(
            SeriesHit(id=15, title="Example", slug="example"),
            (CatalogIssue(501, 1, "1"),),
            "a" * 64,
            Publication(id=501, title="Example TP", slug="example-tp"),
        )
        await record_edition_identity(db, issue, selection, sec_user.id)
        assert not await db.scalar(select(SeriesExternalIdentity))
        await save_index(db, issue.id, "locg", "501", "15", (entry(1, "Story", "Hero", "Main"),))
        path = f"/issues/{issue.id}/contents"
    assert (await get(reader, path))["total"] == 1
    async with sec_db.begin() as db:
        await db.execute(update(IssueContent).values(issue_external_id="502"))
    assert not (await get(reader, path))["items"]
    async with sec_db.begin() as db:
        await db.execute(
            update(IssueContent).values(issue_external_id="501", series_external_id="16")
        )
    assert not (await get(reader, path))["items"]


async def test_story_byline_and_literal_evidence_stay_distinct(reader, sec_db):
    async with sec_db.begin() as db:
        await pair(db)
        cid = await db.scalar(
            select(IssueContent.id).where(IssueContent.source == "locg", IssueContent.issue_id == 1)
        )
        for i, link in enumerate(("60", None)):
            db.add(
                ContentCredit(
                    content_id=cid,
                    position=i,
                    linked_person_id=link,
                    literal_text="Alex Writer",
                    role="Writer",
                    credit_scope="story",
                )
            )
    entries = (await get(reader, "/issues/1/contents"))["items"]
    locg = next(row for row in entries if row["source"] == "locg")
    assert len(locg["credits"]) == 4
    bylines = [c for c in locg["credits"] if c["name"] == "Alex Writer"]
    assert len(bylines) == 2 and bylines[0]["profile_id"] and not bylines[1]["profile_id"]
    assert {c["external_id"] for c in locg["credits"]} == {"60", "61", "62", None}


async def test_content_scope_and_reverification(reader, sec_db):
    async with sec_db.begin() as db:
        people = await seed_cast(db)
        alias = "Hero, Jr."
        view = await read_issue_library(db, 1)
        await save_issue_library(
            db, 1, edit(view, ["Local", alias], {alias: people["Hero"], "Local": None})
        )
    saved = await get(reader, "/issues/1/characters")
    assert [(r["name"], r["profile_id"]) for r in saved["items"]] == [
        ("Local", None),
        (alias, people["Hero"]),
    ]
    entries = await get(reader, "/issues/1/contents?limit=1&offset=1")
    assert entries["total"] == 3 and entries["has_more"]
    (preview,) = entries["items"]
    assert (preview["type"], preview["kind"], preview["title"]) == (
        "Story Excerpt",
        "preview",
        None,
    )
    (guest,) = preview["appearances"]
    assert guest["profile_id"] == people["Guest"] and guest["name"] == "Guest"
    assert not (await get(reader, f"/characters/{people['Guest']}/issues"))["items"]
    (supplement,) = (await get(reader, "/issues/1/contents?kind=supplement"))["items"]
    assert supplement["type"] == "Text Story"
    async with sec_db.begin() as db:
        await db.execute(
            update(LibraryCharacter)
            .where(LibraryCharacter.id == people["Hero"])
            .values(universe_id="other")
        )
    hero = (await get(reader, "/issues/1/characters"))["items"][1]
    assert hero["name"] == alias and hero["profile_id"] is None and not hero["roles"]
    async with sec_db.begin() as db:
        await db.execute(update(SeriesExternalIdentity).values(verification_state="stale"))
    assert not (await get(reader, "/issues/1/contents"))["items"]


async def test_subject_ids_are_typed_and_rechecked(reader, sec_db):
    sid, iid, bundle = await seed(sec_db)
    profile = bundle.issues[0]
    profile.list_choices = {"teams": ("Capes, Inc",), "locations": ("Denver, Colorado",)}
    profile.resource_ids = {k: ("70",) for k in ("teams", "locations", "universes")}
    profile.universe_choices = universe_choices([{"name": "Earth", "designation": "1"}])
    async with sec_db.begin() as db:
        changes = {k: picked(profile, iid, k) for k in profile.resource_ids}
        await save_issue_library(db, iid, review(await read_issue_library(db, iid), **changes))
    subjects = (await get(reader, f"/issues/{iid}/subjects"))["items"]
    assert len({s["profile_id"] for s in subjects}) == 3
    assert [s["name"] for s in subjects] == ["Capes, Inc", "Denver, Colorado", "Earth"]
    for s in subjects:
        path = f"/subjects/{s['profile_id']}"
        assert (await get(reader, path))["kind"] == s["kind"]
        assert (await get(reader, path + "/issues"))["items"][0]["id"] == iid
    async with sec_db.begin() as db:
        await db.execute(
            update(SeriesExternalIdentity)
            .where(SeriesExternalIdentity.series_id == sid)
            .values(verification_state="stale")
        )
    assert all(
        s["stale"] and s["profile_id"] is None
        for s in (await get(reader, f"/issues/{iid}/subjects"))["items"]
    )
    await get(reader, path, 404)
    await get(reader, path + "/issues", 404)


async def test_catalog_never_implies_ownership_and_choices_are_per_file(reader, linked, tmp_path):  # noqa: F811
    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        await synchronize(db, [iid])
    path = f"/issues/{iid}"
    variants = (await get(reader, path + "/variants"))["items"]
    assert len(variants) == 3 and variants[0]["primary"]
    momoko = next(v for v in variants if "Momoko" in v["name"])
    assert {p["provider"] for p in momoko["providers"]} == {"gcd", "locg", "metron"}
    assert len(momoko["providers"]) == 3
    assert momoko["identifiers"][0]["confidence"] == "corroborated"
    assert (await get(reader, path + "/ownership"))["items"] == []
    async with factory.begin() as db:
        root = LibraryRoot(name="Copies", path=str(tmp_path), allow_managed_writes=False)
        db.add(root)
        await db.flush()
        (await db.get(Issue, iid)).status = IssueStatus.OWNED
        for i in range(2):
            db.add(
                LibraryFile(
                    file_path=str(tmp_path / f"{i}-private.cbz"),
                    file_name=f"{i}-private.cbz",
                    file_size=123,
                    file_format=FileFormat.CBZ,
                    file_modified_at=datetime.now(UTC),
                    library_root_id=root.id,
                    issue_id=iid if i == 0 else None,
                    copy_issue_id=iid if i else None,
                    storage_mode=LibraryFileStorageMode.REFERENCED,
                    source_signature={"inode": i + 42},
                )
            )
    files = (await get(reader, path + "/ownership"))["items"]
    assert [f["primary"] for f in files] == [True, False]
    assert all(f["cover_status"] == "unidentified" and f["variant_id"] is None for f in files)
    async with factory.begin() as db:
        fid = files[0]["id"]
        before = await file_variants.review(db, iid, fid)
        await file_variants.choose(db, iid, fid, before.revision, str(momoko["id"]))
    primary, copy = (await get(reader, path + "/ownership"))["items"]
    assert primary["cover_status"] == "manual" and primary["variant_id"] == momoko["id"]
    assert copy == files[1]
    async with factory.begin() as db:
        await db.execute(
            update(IssueCoverListing)
            .where(IssueCoverListing.source == "metron_api")
            .values(barcode="75960620427400121")
        )
        await synchronize(db, [iid])
    primary, copy = (await get(reader, path + "/ownership"))["items"]
    assert primary["cover_status"] == "review" and primary["variant_id"] is None
    assert copy == files[1]
