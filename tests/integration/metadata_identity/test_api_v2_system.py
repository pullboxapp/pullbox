"""Read-only v2 observations; the scheduler and all probes stay stopped."""

import json
from datetime import UTC, datetime

from pullbox.models.health import (
    HealthCurrentStatus,
    HealthStatus,
)
from tests.integration.metadata_identity.test_api_v2_foundation import access as access
from tests.integration.metadata_identity.test_api_v2_foundation import sec_db as sec_db

pytest_plugins = ["conftest_security"]
PRIVATE = "private-value"


def observation(
    component, name, *, summary=False, subject=None, details=None, state=HealthStatus.HEALTHY
):
    return dict(
        component=component,
        check_name=name,
        subject_key=subject,
        subject_label=PRIVATE,
        status=state,
        is_summary=summary,
        message=PRIVATE,
        details_json=json.dumps({"private": PRIVATE, **(details or {})}),
        checked_at=datetime.now(UTC),
        response_time_ms=154.2,
    )


def current(component, name, **kwargs):
    data = observation(component, name, **kwargs)
    return HealthCurrentStatus(
        current_key="summary" if data["is_summary"] else name,
        subject_key_norm=data["subject_key"] or "",
        **data,
    )


async def test_health_overview_only_returns_allowlisted_summaries(access, sec_db):
    call = access
    assert (await call("/health", key="health"))["status"] == "unknown"
    await call("/health", status=403)
    await call("/health/system", key="health", status=404)
    async with sec_db.begin() as db:
        db.add_all(
            [
                current("metadata", "sources", summary=True),
                current(
                    "metadata",
                    "locg",
                    details={"state": "waiting", "resume_at": "2027-01-02T03:00:00Z"},
                    state=HealthStatus.UNKNOWN,
                ),
                current("metadata", "locg_artwork", details={"state": PRIVATE}),
                current("filesystem", "accessibility", summary=True),
                current("filesystem", "Library Root: " + PRIVATE),
                current(
                    "indexers",
                    "indexer_summary",
                    subject="15",
                    summary=True,
                    state=HealthStatus.UNHEALTHY,
                ),
                current(
                    "indexers",
                    "connectivity",
                    summary=True,
                    state=HealthStatus.UNKNOWN,
                    details={"state": "disabled"},
                ),
                current(PRIVATE, PRIVATE, summary=True),
            ]
        )
    result = await call("/health", key="health")
    assert result["status"] == "healthy" and len(result["components"]) == 3
    assert result["summary"]["healthy"] == 2 and result["summary"]["unknown"] == 1
