"""Catalog settings and controls exercise the real authentication middleware."""

import os
import re
import sys
from unittest.mock import Mock

import pytest

from pullbox.models.config import SystemConfig
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from tests.unit.test_catalog_reader import installed_reader
from tests.unit.test_catalog_service import Server

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest_plugins = ["conftest_security"]
METADATA_URLS = ("/settings?tab=metadata", "/htmx/settings/metadata")


@pytest.fixture
def local_catalog(tmp_path, monkeypatch):
    service = Server(tmp_path).service(tmp_path / "local")
    monkeypatch.setattr("pullbox.services.catalog.service.get_catalog_service", lambda: service)
    return service


async def test_catalog_status_is_authenticated(unauthenticated_client, sec_user, local_catalog):
    response = await unauthenticated_client.get("/api/v1/catalog")
    assert response.status_code == 401


async def test_catalog_writes_require_csrf(authenticated_client, local_catalog):
    response = await authenticated_client.post("/api/v1/catalog/sync")
    assert response.status_code == 403
    response = await authenticated_client.patch(
        "/api/v1/catalog/preferences", json={"automatic_updates": False}
    )
    assert response.status_code == 403
    assert local_catalog.status().requested is False


async def test_operator_can_queue_and_save_preference(
    authenticated_client, local_catalog, monkeypatch
):
    scheduler = Mock()
    scheduler.run_task_now.return_value = "queued"
    monkeypatch.setattr("pullbox.core.scheduler.get_scheduler", lambda: scheduler)
    token = authenticated_client.cookies.get(SESSION_COOKIE_NAME)
    headers = {"X-CSRF-Token": AuthService.get_csrf_token_from_session(token)}
    response = await authenticated_client.post("/api/v1/catalog/sync", headers=headers)
    assert response.status_code == 202
    scheduler.run_task_now.assert_called_once_with("catalog_update")
    response = await authenticated_client.patch(
        "/api/v1/catalog/preferences", headers=headers, json={"automatic_updates": False}
    )
    assert response.status_code == 200
    assert local_catalog.status().automatic_updates is False
    assert local_catalog.status().requested is False


async def test_metadata_settings_explains_local_storage_and_progress(authenticated_client):
    response = await authenticated_client.get("/settings?tab=metadata")
    assert response.status_code == 200
    assert 'id="catalog-download-progress"' in response.text
    assert 'class="app-progress"' in response.text
    assert "app-progress-track" in response.text
    assert "app-progress-fill--interactive" in response.text
    assert 'role="progressbar"' in response.text
    assert "progressPercent" in response.text
    assert "progressValue" in response.text
    assert "await this.$nextTick()" in response.text
    assert "<progress" not in response.text
    assert 'role="status" aria-live="polite"' in response.text
    assert "window.pullboxLiveUpdatesEnabled()" in response.text
    assert "Download catalog" in response.text
    assert "A download never moves or imports comics." in response.text


async def _metadata_settings(client, url):
    response = await client.get(url)
    assert response.status_code == 200
    headings = re.findall(r"<h2\b[^>]*>([^<]+)</h2>", response.text)
    return response.text, headings


@pytest.mark.parametrize("url", METADATA_URLS)
@pytest.mark.parametrize("gcd_api_enabled", [True, False])
async def test_metadata_settings_provider_card_order(
    authenticated_client, monkeypatch, url, gcd_api_enabled
):
    from pullbox.ui import settings_routes

    settings = settings_routes.get_settings().model_copy(
        update={"metadata_gcd_api_v2_enabled": gcd_api_enabled}
    )
    monkeypatch.setattr(settings_routes, "get_settings", lambda: settings)
    _, headings = await _metadata_settings(authenticated_client, url)
    cards = [
        "Metadata priority",
        "Metadata sources",
        "ComicVine access",
        "Local Comic Vine catalog",
        "Metron access",
        "GCD API access",
        "GCD local database",
        "Metadata proxy",
        "Metadata cache",
        "Refresh policy",
    ]
    expected = [card for card in cards if gcd_api_enabled or card != "GCD API access"]
    assert [heading for heading in headings if heading in cards] == expected


@pytest.mark.parametrize("url", METADATA_URLS)
async def test_metadata_settings_publisher_aliases(authenticated_client, url):
    html, headings = await _metadata_settings(authenticated_client, url)
    assert headings.count("Publisher aliases") == 1
    assert 'aria-label="Standard publisher names"' in html
    assert 'hx-post="/htmx/settings/metadata/publisher-aliases"' in html
    assert 'hx-target="#publisher-aliases"' in html
    assert 'id="publisher-alias-name"' in html
    assert 'id="publisher-alias-target"' in html


@pytest.mark.parametrize("url", METADATA_URLS)
async def test_metadata_settings_provider_health_checks(authenticated_client, sec_db, url):
    async with sec_db.begin() as session:
        session.add(SystemConfig(key="health_metron_interval_hours", value="12"))

    html, headings = await _metadata_settings(authenticated_client, url)
    assert headings.count("Provider health checks") == 1
    assert 'id="provider-health"' in html
    assert re.search(r'name="health_metadata_interval_hours"[^>]*value="8"', html)
    assert re.search(r'name="health_metron_interval_hours"[^>]*value="12"', html)


async def test_add_series_labels_local_search_without_api_key(
    authenticated_client, tmp_path, monkeypatch
):
    reader = installed_reader(tmp_path)
    monkeypatch.setattr("pullbox.services.catalog.reader.get_catalog_reader", lambda: reader)
    monkeypatch.setattr("pullbox.providers.metadata.sources.get_catalog_reader", lambda: reader)
    response = await authenticated_client.get("/series/add?q=Batman&source=comicvine_local")
    assert response.status_code == 200
    assert "Search ComicVine local" in response.text
    assert "Batman" in response.text
    assert 'data-series-source="comicvine_local"' in response.text
    assert "Check your API key" not in response.text


async def test_api_keys_cannot_start_catalog_download(
    unauthenticated_client, sec_api_key, local_catalog
):
    readable = await unauthenticated_client.get(
        "/api/v1/catalog", headers={"X-Api-Key": sec_api_key}
    )
    assert readable.status_code == 200
    response = await unauthenticated_client.post(
        "/api/v1/catalog/sync", headers={"X-Api-Key": sec_api_key}
    )
    assert response.status_code == 401
