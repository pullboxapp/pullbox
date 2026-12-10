"""Metadata settings expose masked policy without activating a provider."""

import json
import os
import re
import sys

import pytest

from pullbox.core.encryption import encrypt_secret
from pullbox.models.metadata_source import MetadataSourceConfig

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest_plugins = ["conftest_security"]


async def test_metadata_settings_has_seeded_shared_order_and_preserves_existing_controls(
    authenticated_client,
    sec_db,
):
    async with sec_db.begin() as session:
        session.add(
            MetadataSourceConfig(
                source="metron_api",
                enabled=False,
                priority=1,
                revision=2,
                credential_secret=encrypt_secret("do-not-render-provider-token"),
            )
        )
    response = await authenticated_client.get("/settings?tab=metadata")
    assert response.status_code == 200
    assert 'data-testid="metadata-source-priority"' in response.text
    assert "data-order-controls" in response.text
    assert 'data-testid="metadata-source-health"' in response.text
    assert 'data-testid="metron-access"' in response.text
    assert 'id="metron-token"' in response.text
    assert 'data-testid="gcd-local-access"' in response.text
    assert 'id="gcd-local-path"' in response.text
    assert "Validate and enable GCD" in response.text
    assert "Return to Story Arc preview" not in response.text
    assert "Return to update check" not in response.text
    assert "Read-only" in response.text
    assert 'href="https://www.comics.org/"' in response.text
    assert "licensed separately from Pullbox" in response.text
    assert 'for="metron-token"' in response.text
    assert "Save token" in response.text and "Test token" in response.text
    assert (
        "Remove token" in response.text
        and 'href="https://metron.cloud/accounts/tokens/"' in response.text
    )
    assert 'id="metron-enabled" type="checkbox" role="switch"' in response.text
    assert "Leave this field blank to keep the saved token." not in response.text
    assert "Save metadata priority" in response.text
    assert "Advanced domain priorities" in response.text
    assert "ComicVine access" in response.text and "Local Comic Vine catalog" in response.text
    seed = re.search(r"const seed = (.+);", response.text)
    assert seed
    data = json.loads(seed.group(1))
    assert data[0]["source"] == "metron_api" and data[0]["credential_configured"]
    assert all("credential_secret" not in item for item in data)
    assert "do-not-render-provider-token" not in response.text
    assert "gcd_api_v2" in response.text and "feature_disabled" in response.text


async def test_metadata_settings_htmx_keeps_source_controls_and_never_probes_on_load(
    authenticated_client,
    monkeypatch,
):
    from pullbox.services.metadata_discovery import MetadataSourceRegistry

    async def forbidden(*args, **kwargs):
        raise AssertionError("Rendering settings must not probe providers")

    monkeypatch.setattr(MetadataSourceRegistry, "check", forbidden)
    response = await authenticated_client.get(
        "/settings?tab=metadata", headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert 'data-testid="metadata-source-priority"' in response.text
    assert 'data-testid="metadata-source-health"' in response.text
    assert 'data-testid="metron-access"' in response.text


@pytest.mark.parametrize("arc", ["0", "4/5", "other", "4" * 256, "//example.org"])
async def test_metadata_settings_ignores_invalid_gcd_arc_context(authenticated_client, arc):
    response = await authenticated_client.get(
        "/settings", params={"tab": "metadata", "gcd_arc": arc}
    )
    assert response.status_code == 200
    assert "Return to Story Arc preview" not in response.text


@pytest.mark.parametrize(
    "params",
    [
        {"gcd_arc_check": "0.1"},
        {"gcd_arc_check": "12.0"},
        {"gcd_arc_check": "12/3"},
        {"gcd_arc_check": f"{2**63}.3"},
        {"gcd_arc_check": "12.3", "gcd_arc": "4"},
    ],
)
async def test_metadata_settings_ignores_invalid_arc_check_context(authenticated_client, params):
    response = await authenticated_client.get("/settings", params={"tab": "metadata", **params})
    assert response.status_code == 200
    assert "Return to update check" not in response.text
    assert "Return to Story Arc preview" not in response.text
