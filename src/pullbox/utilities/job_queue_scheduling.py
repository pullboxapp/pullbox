"""Resource boundaries for the shared utility dispatcher."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from typing import TYPE_CHECKING

from pullbox.utilities.models import JobType

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pullbox.utilities.models import UtilityJob

MAX_READ_JOBS = 2
FOREGROUND_GRACE_SECONDS = 0.1


def shared_reader(job: UtilityJob) -> bool:
    """Allow only known non-mutating plans, never a caller-supplied priority flag."""
    if job.job_type not in {
        JobType.EXPORT_LIBRARY,
        JobType.METADATA_ENRICHMENT,
        JobType.LIBRARY_PERMISSIONS,
    }:
        return False
    try:
        config = json.loads(job.config) if isinstance(job.config, str) else job.config
    except (ValueError, RecursionError):
        return False
    if not isinstance(config, dict):
        return False
    if job.job_type == JobType.EXPORT_LIBRARY:
        return True
    if job.job_type == JobType.LIBRARY_PERMISSIONS:
        return config.get("run_mode") == "dry_run"

    from pullbox.utilities.executors.metadata_enrichment import EnrichmentExecutor

    return EnrichmentExecutor().independent_reads(config)


class ForegroundActivity:
    """Give interactive requests a bounded head start between transactions."""

    def __init__(self) -> None:
        self._active = 0
        self._idle = asyncio.Event()
        self._idle.set()

    @contextmanager
    def request(self) -> Iterator[None]:
        self._active += 1
        self._idle.clear()
        try:
            yield
        finally:
            self._active -= 1
            if not self._active:
                self._idle.set()

    async def checkpoint(self) -> None:
        if self._active:
            try:
                async with asyncio.timeout(FOREGROUND_GRACE_SECONDS):
                    await self._idle.wait()
            except TimeoutError:
                # A long-lived request or busy browser must not starve the queue.
                pass
