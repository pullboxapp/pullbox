"""Qualify the public contract across all valid grants, with and without Reading."""

from itertools import combinations

import pytest

from pullbox.config import get_settings
from pullbox.core.api_keys import ApiScope
from pullbox.models.issue import Issue
from tests.integration.metadata_identity.test_api_v2_foundation import CAPABILITIES, issue_key
from tests.integration.metadata_identity.test_api_v2_foundation import sec_db as sec_db
from tests.integration.metadata_identity.test_reader_qualification import _library

pytest_plugins = ["conftest_security"]


@pytest.fixture(autouse=True, params=[True, False], ids=["reader", "no-reader"])
def reading_enabled(request, monkeypatch):
    settings = get_settings().model_copy(update={"reader_enabled": request.param})
    monkeypatch.setattr("pullbox.app.get_runtime_settings", lambda: settings)
    return request.param


def valid_grants():
    for size in range(1, len(ApiScope) + 1):
        for grants in combinations(ApiScope, size):
            if ApiScope.READING_WRITE not in grants or ApiScope.READING_READ in grants:
                yield list(grants)


async def test_capabilities_docs_and_dispatch_agree(
    reading_enabled, authenticated_client, unauthenticated_client, sec_db, tmp_path
):
    client = unauthenticated_client
    _, (entry,) = await _library(sec_db, tmp_path, count=1)
    async with sec_db() as db:
        series_id = (await db.get(Issue, entry.issue_id)).series_id
    ids = {"series_id": series_id, "issue_id": entry.issue_id, "arc_id": entry.story_arc_id}
    schema = (await client.get("/openapi.json")).json()
    operations = {
        (verb.upper(), path): set(operation["x-required-scopes"])
        for path, methods in schema["paths"].items()
        for verb, operation in methods.items()
    }
    assert len(operations) == (17 if reading_enabled else 13)
    # All keys belong to one owner, so accepted edits share a single revision.
    version = 0
    for grants in valid_grants():
        headers, _ = await issue_key(authenticated_client, grants)
        info = (await client.get(CAPABILITIES, headers=headers)).json()
        assert set(info["scopes"]) == set(grants)
        assert set(info["operations"]) == {
            f"{verb} {path}"
            for (verb, path), required in operations.items()
            if required.issubset(grants)
        }
        for (verb, path), required in operations.items():
            body = None
            if verb == "PUT":
                field = "completed" if path.endswith("/completion") else "want_to_read"
                body = {"expected_version": version, field: True}
            result = await client.request(verb, path.format(**ids), headers=headers, json=body)
            if required.issubset(grants):
                assert result.status_code == 200, (grants, verb, path)
                if verb == "PUT":
                    version = result.json()["state"]["state_version"]
            else:
                assert result.status_code == 403, (grants, verb, path)
                assert result.json()["error"]["code"] == "INSUFFICIENT_SCOPE"
