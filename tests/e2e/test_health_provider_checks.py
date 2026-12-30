"""Exercise provider health without contacting an external service."""

from datetime import UTC, datetime

import pytest
from playwright.sync_api import expect
from sqlalchemy import update

from pullbox.core.encryption import encrypt_secret
from pullbox.core.provider_timing import LatencySample
from pullbox.database import get_session_factory
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.services.health_service import HealthService

pytestmark = pytest.mark.e2e


def test_interval_settings_and_individual_check(authed_page, seeded_server):
    async def enable_metron():
        stamp = datetime.now(UTC)
        async with get_session_factory().begin() as db:
            await db.execute(
                update(MetadataSourceConfig)
                .filter_by(source="metron_api")
                .values(
                    enabled=True,
                    credential_secret=encrypt_secret("offline-example"),
                    last_tested_at=stamp,
                    last_status="ok",
                    last_success_at=stamp,
                )
            )
            await HealthService().run_check(
                db, "metadata", sample=LatencySample("metron_api", stamp, 3200)
            )

    seeded_server.run_on_server(enable_metron())
    page = authed_page
    page.goto(f"{seeded_server}/settings?tab=metadata")
    form = page.locator("#provider-health")
    shared = form.get_by_label("Shared interval in hours")
    metron = form.get_by_label("Metron interval in hours")
    save = form.get_by_role("button", name="Save health settings")
    expect(shared).to_have_value("8")
    expect(metron).to_have_value("")
    shared.fill("12")
    metron.fill("3")
    form.get_by_role("button", name="Reset").click()
    expect(metron).to_have_value("")
    expect(shared).to_have_value("8")
    for value in ("4", ""):
        shared.fill("12")
        metron.fill(value)
        with page.expect_response(
            lambda r: r.url.endswith("/api/v1/config") and r.request.method == "PUT"
        ) as response:
            save.click()
        assert response.value.ok
        page.reload()
        expect(shared).to_have_value("12")
        expect(metron).to_have_value(value)

    calls = []

    def intercept(route):
        calls.append(route.request.url)
        route.fulfill(json={"state": "healthy", "message": "Live check succeeded."})

    page.route("**/api/v1/health/metadata/*/check", intercept)
    page.goto(f"{seeded_server}/health/metadata")
    with page.expect_response("**/api/v1/health/metadata/refresh"):
        page.get_by_test_id("health-detail-refresh-button").click()
    button = page.get_by_role("button", name="Check Metron live")
    expect(button).to_be_visible()
    row = page.locator(".health-check-row").filter(has=button)
    expect(row).to_contain_text("Response: 3.2s")
    expect(row).to_contain_text("Degraded")
    expect(row).not_to_contain_text("Unavailable")
    assert not calls
    button.click()
    expect(page.get_by_text("Live check succeeded.", exact=True)).to_be_visible()
    assert calls == [f"{seeded_server}/api/v1/health/metadata/metron_api/check"]
    page.goto(f"{seeded_server}/settings?tab=metadata")
    link = page.get_by_test_id("settings-metadata-health-metron_api")
    expect(link).to_contain_text("Degraded")
    link.click()
    expect(page).to_have_url(f"{seeded_server}/health/metadata#health-metron_api")
    expect(page.locator("#health-metron_api")).to_be_in_viewport()
    expect(page.locator("#health-metron_api a")).to_have_attribute(
        "href", "/settings?tab=metadata#metron-access"
    )


@pytest.mark.parametrize(
    "tab,component", [("indexers", "indexers"), ("clients", "download_clients")]
)
def test_saved_health_and_scoped_recheck(authed_page, seeded_server, tab, component):
    from pullbox.models.client import DownloadClientConfig
    from pullbox.models.download import DownloadClientType
    from pullbox.models.health import HealthStatus
    from pullbox.models.indexer import IndexerConfig, IndexerType
    from pullbox.services.health_persistence import persist_health_outcomes
    from pullbox.services.health_types import CheckOutcome

    async def seed():
        async with get_session_factory().begin() as db:
            common = dict(
                name="Offline example",
                url="https://offline.invalid",
                enabled=True,
                last_success_at=datetime.now(UTC),
            )
            config = (
                IndexerConfig(**common, indexer_type=IndexerType.NEWZNAB, api_key="")
                if tab == "indexers"
                else DownloadClientConfig(**common, client_type=DownloadClientType.SABNZBD)
            )
            db.add(config)
            await db.flush()
            await persist_health_outcomes(
                db,
                [
                    CheckOutcome(
                        component,
                        "summary",
                        HealthStatus.UNHEALTHY,
                        "Service unavailable",
                        subject_key=str(config.id),
                        subject_label=config.name,
                        actionable_guidance="Verify the service address.",
                    )
                ],
            )
            return config.id

    key = seeded_server.run_on_server(seed())
    page = authed_page
    calls = []

    def intercept(route):
        calls.append(route.request.url)
        route.fulfill(json={"state": "healthy", "message": "Check finished."})

    page.route("**/api/v1/health/**/refresh", intercept)
    page.route("**/api/v1/clients/*/test*", intercept)
    page.route("**/api/v1/indexers/*/test*", intercept)
    page.goto(f"{seeded_server}/settings?tab={tab}")
    saved = page.get_by_test_id(f"settings-{tab}-health-{key}")
    expect(saved).to_contain_text("Unhealthy")
    saved.click()
    expect(page).to_have_url(f"{seeded_server}/health/{component}/{key}")
    expect(page.get_by_text("Verify the service address.", exact=True)).to_be_visible()
    assert calls == []
    with page.expect_response("**/api/v1/health/**/refresh"):
        page.get_by_test_id("health-detail-refresh-button").click()
    assert calls == [f"{seeded_server}/api/v1/health/{component}/{key}/refresh"]
    page.get_by_test_id("health-subject-settings").click()
    expect(page).to_have_url(f"{seeded_server}/settings?tab={tab}#health-{tab}-{key}")
    expect(saved).to_be_in_viewport()
