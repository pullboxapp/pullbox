"""Conservative utility resource classes and foreground priority."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from pullbox.api.middleware import RequestLoggingMiddleware
from pullbox.utilities.job_queue_scheduling import ForegroundActivity, shared_reader
from pullbox.utilities.models import JobType, UtilityJob


@pytest.mark.parametrize("kind", list(JobType))
def test_only_verified_read_plans_can_share(kind):
    job = UtilityJob(
        job_type=kind,
        config=json.dumps({"mode": "preview", "run_mode": "dry_run", "priority": "interactive"}),
    )
    assert shared_reader(job) == (
        kind in {JobType.METADATA_ENRICHMENT, JobType.EXPORT_LIBRARY, JobType.LIBRARY_PERMISSIONS}
    )
    job.config = "not-json"
    assert not shared_reader(job)


@pytest.mark.parametrize(
    "config",
    [
        {"mode": "apply"},
        {"mode": "preview", "online_source": "metron"},
        {"mode": "preview", "creator_credits": True},
        {"mode": "preview", "character_profiles": True},
        {"mode": "preview", "creator_profiles": True},
        {"mode": "preview", "character_appearances": True},
    ],
)
def test_discovery_and_provider_requests_are_not_local_reads(config):
    assert not shared_reader(
        UtilityJob(job_type=JobType.METADATA_ENRICHMENT, config=json.dumps(config))
    )
    assert not shared_reader(
        UtilityJob(job_type=JobType.LIBRARY_PERMISSIONS, config='{"run_mode":"apply"}')
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "headers", "priority"),
    [
        ("POST", [], True),
        ("GET", [(b"sec-fetch-dest", b"document")], True),
        ("GET", [(b"hx-boosted", b"true")], True),
        ("GET", [(b"hx-request", b"true")], False),
        ("GET", [], False),
    ],
)
async def test_foreground_priority_skips_polling_and_releases_on_error(method, headers, priority):
    activity = ForegroundActivity()
    app = SimpleNamespace(state=SimpleNamespace(utility_foreground=activity))
    req = Request(
        {"app": app, "type": "http", "path": "/utilities", "method": method, "headers": headers}
    )
    waiting = None

    async def handle(request):
        nonlocal waiting
        waiting = asyncio.create_task(activity.checkpoint())
        await asyncio.sleep(0)
        assert waiting.done() is not priority
        raise ValueError("handler failed")

    with pytest.raises(ValueError, match="handler failed"):
        await RequestLoggingMiddleware(app).dispatch(req, handle)
    await asyncio.wait_for(waiting, 1)
    finished = asyncio.create_task(activity.checkpoint())
    await asyncio.sleep(0)
    assert finished.done()


@pytest.mark.asyncio
async def test_concurrent_tabs_do_not_release_early_or_starve_workers():
    activity = ForegroundActivity()
    with activity.request():
        with activity.request():
            waiting = asyncio.create_task(activity.checkpoint())
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not waiting.done()
        await asyncio.wait_for(waiting, 1)
