"""Only an interactive, fresh, explicitly selected checksum can be accepted."""

import re
import sys
from pathlib import Path

import pytest

from pullbox.models.library import LibraryFile
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from tests.integration.metadata_identity.test_checksum_baselines import _old_file
from tests.integration.metadata_identity.test_conversion_checksum_recovery import _historical
from tests.integration.metadata_identity.test_library_paired_conversion import (
    paired_conversion_setting,  # noqa: F401
)
from tests.integration.metadata_identity.test_rescan_checksums import _import

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest_plugins = ["conftest_security"]

URL = "/utilities/reconcile-metadata"


async def test_manual_baselines_are_separate_opt_in_only(authenticated_client, sec_db, tmp_path):
    async with sec_db() as session:
        file, path = await _old_file(session, tmp_path)
        await session.commit()
    landing = await authenticated_client.get(URL + "?checksums=true")
    assert "Review current copies" in landing.text and path.name not in landing.text
    page = await authenticated_client.get(URL + "?checksums=true&baselines=true")
    card = page.text.split('id="legacy-checksums"')[1].split("</section>")[0]
    assert path.name in card and "No original checksum" in card
    assert "Trust selected copies" in card and "Select all" not in card
    assert "Original import" not in card and "At import:" not in card
    token = re.search(r'name="checksum" value="([^"]+)"', card).group(1)
    cookie = authenticated_client.cookies.get(SESSION_COOKIE_NAME)
    headers = {
        "HX-Request": "true",
        "Origin": "http://testserver",
        "X-CSRF-Token": AuthService.get_csrf_token_from_session(cookie),
    }
    result = await authenticated_client.post(
        URL + "/checksums", data={"checksum": token, "baselines": "true"}, headers=headers
    )
    assert "Confirmed 1 checksum." in result.text
    async with sec_db() as session:
        assert (await session.get(LibraryFile, file.id)).file_hash


async def test_checksum_review_requires_preview_selection_and_csrf(
    authenticated_client, sec_db, tmp_path
):
    async with sec_db() as session:
        _, file, _, path, output = await _import(session, tmp_path, legacy=True)
        lid = file.id
        await session.commit()
    landing = await authenticated_client.get(URL)
    assert "Review legacy checksums" in landing.text and 'name="checksum"' not in landing.text
    page = await authenticated_client.get(URL + "?checksums=true")
    assert path.name in page.text and "Confirm selected checksums" in page.text
    assert "Original import" in page.text and "Verified conversion" not in page.text
    token = re.search(r'name="checksum" value="([^"]+)"', page.text).group(1)
    headers = {"HX-Request": "true", "Origin": "http://testserver"}
    data = {"checksum": token}
    action = URL + "/checksums"
    assert (await authenticated_client.post(action, data=data, headers=headers)).status_code == 403
    cookie = authenticated_client.cookies.get(SESSION_COOKIE_NAME)
    headers["X-CSRF-Token"] = AuthService.get_csrf_token_from_session(cookie)
    denied = await authenticated_client.post(action, data={"checksum": "bad"}, headers=headers)
    assert "Nothing was changed" in denied.text
    async with sec_db() as session:
        assert (await session.get(LibraryFile, lid)).file_hash is None
    result = await authenticated_client.post(action, data=data, headers=headers)
    assert "Confirmed 1 checksum." in result.text and "No files were changed." in result.text
    retry = await authenticated_client.post(action, data=data, headers=headers)
    assert "Nothing was changed" in retry.text
    async with sec_db() as session:
        assert (await session.get(LibraryFile, lid)).file_hash == output["content_digest"]


@pytest.mark.usefixtures("paired_conversion_setting")
async def test_conversion_checksum_review_identifies_verification_source(
    authenticated_client, sec_db, tmp_path
):
    copy = await _historical(sec_db, tmp_path)
    page = await authenticated_client.get(URL + "?checksums=true")
    assert copy.path.name in page.text
    assert "Verified conversion" in page.text and "Original import" not in page.text
    assert "After conversion:" in page.text and copy.digest in page.text
    assert "At import:" not in page.text
    async with sec_db() as session:
        assert (await session.get(LibraryFile, copy.fid)).file_hash is None
