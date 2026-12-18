"""Character profiles are shared while credited and refresh only on explicit confirmation."""

import hashlib
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.models import LibraryCharacter
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services import cover_resolver
from pullbox.services.character_profiles import details
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.services.metadata_identity_review import reject_verified_link
from pullbox.services.metadata_writer_identity import metadata_write_scope
from tests.ui.test_character_enrichment import (
    PROFILES,
    answer,
    proof,
)
from tests.ui.test_character_enrichment import (
    manager as manager,
)
from tests.ui.test_character_enrichment import (
    profiles as profiles,
)
from tests.ui.test_enrichment_jobs import headers, post

pytest_plugins = ["conftest_security"]


def portraits(tmp_path, monkeypatch, key):
    monkeypatch.setattr(cover_resolver, "resolve_covers_dir", AsyncMock(return_value=tmp_path))
    stem = hashlib.sha256(repr(("metron_api", key, "")).encode()).hexdigest()
    path = tmp_path / "characters" / f"{stem}.jpg"
    thumb = path.parent / "thumbnails" / path.name
    thumb.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"portrait")
    thumb.write_bytes(b"thumbnail")
    return path, thumb


async def reject(db, iid, key):
    ref = ExternalIdentityRef(IdentityNamespace.METRON, MetadataEntityKind.ISSUE, key)
    await reject_verified_link(db, iid, ref, 1, "a" * 64)


async def test_cleanup_waits_for_last_credit_and_outer_commit(
    sec_db, profiles, tmp_path, monkeypatch
):
    _, cid, _ = profiles
    path, thumb = portraits(tmp_path, monkeypatch, "60")
    async with sec_db.begin() as db:
        await reject(db, 1, "101")
        await reject(db, 2, "102")
    async with sec_db() as db:
        assert await db.get(LibraryCharacter, cid)
        assert not await db.scalar(
            select(LibraryCharacter).where(LibraryCharacter.external_id == "61")
        )
        assert await db.scalar(select(LibraryCharacter).where(LibraryCharacter.external_id == "67"))
        async with metadata_write_scope(db):
            await reject(db, 3, "111")
        assert path.is_file() and thumb.is_file()
        await db.rollback()
    async with sec_db.begin() as db:
        assert await db.get(LibraryCharacter, cid)
        assert path.is_file() and thumb.is_file()
        async with metadata_write_scope(db):
            await reject(db, 3, "111")
        assert path.is_file() and thumb.is_file()
    async with sec_db() as db:
        assert not await db.get(LibraryCharacter, cid)
    assert not path.exists() and not thumb.exists()


@pytest.mark.parametrize("case", ["rollback", "changed", "symlink", "hardlink"])
async def test_unlink_preserves_rolled_back_changed_or_protected_files(
    profiles, sec_db, tmp_path, monkeypatch, case
):
    path, thumb = portraits(tmp_path, monkeypatch, "61")
    other = tmp_path / "untouched"
    other.write_bytes(b"original")
    if case in ("symlink", "hardlink"):
        path.unlink()
        if case == "symlink":
            path.symlink_to(other)
        else:
            path.hardlink_to(other)
    async with sec_db.begin() as db:
        nested = await db.begin_nested()
        await reject(db, 1, "101")
        if case == "rollback":
            await nested.rollback()
        else:
            await nested.commit()
        if case == "changed":
            path.write_bytes(b"replaced during unlink")
    assert path.exists() and other.read_bytes() == b"original"
    assert thumb.exists() == (case == "rollback")
    async with sec_db() as db:
        person = await db.scalar(
            select(LibraryCharacter).where(LibraryCharacter.external_id == "61")
        )
        assert bool(person) == (case == "rollback")


@pytest.mark.parametrize("scope", ["library", "series"])
async def test_refresh_only_reviewed_saved_profiles(
    authenticated_client, profiles, sec_db, manager, tmp_path, monkeypatch, scope
):
    sid, _, load = profiles
    client = authenticated_client
    path = PROFILES + ("?scope=library" if scope == "library" else f"?series_id={sid}")
    old, thumb = portraits(tmp_path, monkeypatch, "62")
    async with sec_db.begin() as db:
        person = await db.scalar(
            select(LibraryCharacter).where(LibraryCharacter.external_id == "62")
        )
        person.image_url = "https://static.metron.cloud/media/character/old.jpg"
        stamp = person.checked_at
        cid = person.id
        assert (await details(db, cid)).name == "Already checked"
    _, missing = await proof(client, path)
    assert "Refresh saved" in missing
    token, refresh = await proof(client, path + "&mode=refresh")
    assert "Refresh 1 profile" in refresh and "Estimated Metron lookups: 1" in refresh
    assert "Already checked" in refresh and "Dawn" not in refresh
    load.assert_not_awaited()
    job = await post(client, PROFILES, preview_token=token)
    assert job == await post(client, PROFILES, preview_token=token)
    await manager.dispatch_next()
    load.assert_awaited_once_with("62")
    page = (await client.get(job)).text
    assert "Profile refreshed" in page and "mode=refresh" in page
    async with sec_db() as db:
        person = await db.get(LibraryCharacter, cid)
        assert person.checked_at > stamp and person.name == "Hero 62"
        assert (await details(db, cid)).description == "New profile"
        assert not (
            await db.scalar(select(LibraryCharacter).where(LibraryCharacter.external_id == "60"))
        ).checked_at
    assert not old.exists() and not thumb.exists()
    load.assert_awaited_once()


@pytest.mark.parametrize("case", ["changed", "queued", "during", "wrong", "timeout", "same_image"])
async def test_refresh_protects_existing_cache(
    authenticated_client, sec_db, profiles, manager, tmp_path, monkeypatch, case
):
    sid, _, load = profiles
    client = authenticated_client
    path, thumb = portraits(tmp_path, monkeypatch, "62")
    async with sec_db.begin() as db:
        row = await db.scalar(select(LibraryCharacter).where(LibraryCharacter.external_id == "62"))
        row.image_url = answer("62").data.image_url
        row.description = "Saved"
        cid, stamp = row.id, row.checked_at

    async def change():
        async with sec_db.begin() as db:
            person = await db.get(LibraryCharacter, cid)
            person.checked_at = datetime.now(UTC) + timedelta(seconds=10)
            person.description = "More recent"

    async def lookup(key):
        if case == "during":
            await change()
        if case == "timeout":
            raise MetadataSourceError(SourceStatus.TIMEOUT)
        return answer("61" if case == "wrong" else key)

    load.side_effect = lookup
    token, _ = await proof(client, PROFILES + f"?series_id={sid}&mode=refresh")
    if case == "changed":
        await change()
        response = await client.post(
            PROFILES, data={"preview_token": token}, headers=headers(client)
        )
        assert response.status_code == 409
    else:
        await post(client, PROFILES, preview_token=token)
        if case == "queued":
            await change()
        await manager.dispatch_next()
    assert load.await_count == int(case not in ("changed", "queued"))
    async with sec_db() as db:
        person = await db.get(LibraryCharacter, cid)
        if case in ("changed", "queued", "during"):
            assert person.description == "More recent"
        elif case == "same_image":
            assert person.description == "New profile"
        else:
            assert person.checked_at == stamp and person.description == "Saved"
    assert path.is_file() and thumb.is_file()
