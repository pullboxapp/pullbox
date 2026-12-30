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
