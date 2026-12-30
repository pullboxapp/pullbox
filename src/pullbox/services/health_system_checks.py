"""System-resource-specific health check implementation."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pullbox.models.health import HealthCurrentStatus, HealthStatus
from pullbox.models.library import LibraryRoot
from pullbox.services.health_helpers import (
    _STATUS_PRECEDENCE,
    _coerce_pathlike,
    _serialize_sub_check,
)
from pullbox.services.health_resources import ResourceScope, read_scope, sample_rates
from pullbox.services.health_signals import parse_health_details
from pullbox.services.health_types import CheckOutcome, SubCheckOutcome

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.config import PullboxSettings

_FS_FREE_DEGRADED_GB = 50.0
_FS_FREE_UNHEALTHY_GB = 10.0
_FS_FREE_DEGRADED_PCT = 10.0
_FS_FREE_UNHEALTHY_PCT = 3.0
_SYSTEM_CPU_LOAD_DEGRADED = 0.9
_SYSTEM_CPU_LOAD_UNHEALTHY = 1.25
_SYSTEM_MEMORY_AVAILABLE_DEGRADED_GB = 2.0
_SYSTEM_MEMORY_AVAILABLE_UNHEALTHY_GB = 1.0
_SWAP_WARNING_BPS = 64 * 1024
_SWAP_CRITICAL_BPS = 1024**2
_Result = tuple[SubCheckOutcome, str]


async def check_system_resources(
    session: AsyncSession,
    settings: PullboxSettings | None,
    *,
    check_cpu: Callable[[], Awaitable[tuple[SubCheckOutcome, str]]],
    check_memory: Callable[[], Awaitable[tuple[SubCheckOutcome, str]]],
    swap_memory: Callable[[], Any],
    check_disk: Callable[[Path, str], Awaitable[tuple[SubCheckOutcome, str]]],
) -> CheckOutcome:
    """Read the previous counters without replaying older checks or polling."""
    scope = await asyncio.to_thread(read_scope)
    try:
        swap = await asyncio.to_thread(swap_memory)
    except OSError:
        swap = None
    io_bytes = scope.swap_io
    if not scope.container and swap is not None:
        sin, sout = getattr(swap, "sin", None), getattr(swap, "sout", None)
        if isinstance(sin, int) and isinstance(sout, int):
            io_bytes = sin + sout
    saved = await session.scalar(
        select(HealthCurrentStatus.details_json).where(
            HealthCurrentStatus.component == "system",
            HealthCurrentStatus.is_summary.is_(True),
            HealthCurrentStatus.subject_key_norm == "",
        )
    )
    previous = (parse_health_details(saved) or {}).get("sample")
    sample = sample_rates(scope, previous if isinstance(previous, dict) else {}, io_bytes)
    cpu = await _cpu(scope, sample, check_cpu)
    memory = await _memory(scope, check_memory)
    resource_checks = [
        cpu,
        memory,
        check_system_swap(scope, swap, sample, memory[0].status),
        await _disks(session, settings, check_disk),
    ]
    sub_checks = [check for check, _guidance in resource_checks]
    guidance_parts = [guidance for _check, guidance in resource_checks if guidance]
    worst_status = max(
        (check.status for check in sub_checks),
        key=lambda status: _STATUS_PRECEDENCE.get(status, 0),
        default=HealthStatus.UNKNOWN,
    )

    critical_checks = [check.name for check in sub_checks if check.status == HealthStatus.UNHEALTHY]
    warning_checks = [check.name for check in sub_checks if check.status == HealthStatus.DEGRADED]

    if "Disk pressure" in critical_checks:
        msg = "Disk pressure critical"
    elif "Memory pressure" in critical_checks:
        msg = "Memory pressure critical"
    elif "CPU load" in critical_checks:
        msg = "CPU load elevated"
    elif "Swap pressure" in critical_checks:
        msg = "Swap pressure elevated"
    elif warning_checks:
        msg = "Resources running hot"
    elif worst_status == HealthStatus.UNKNOWN:
        msg = "Some resource measurements unavailable"
    else:
        msg = "Resources normal"

    return CheckOutcome(
        component="system",
        check_name="resources",
        status=worst_status,
        message=msg,
        details={
            "checks": [_serialize_sub_check(check) for check in sub_checks],
            "environment": scope.shared,
            "container": scope.container,
            "sample": sample,
        },
        actionable_guidance=" ".join(dict.fromkeys(guidance_parts)),
        sub_checks=tuple(sub_checks),
    )


def _device(path: Path) -> int | None:
    try:
        return path.stat().st_dev
    except OSError:
        return None


async def _disks(
    session: AsyncSession,
    settings: PullboxSettings | None,
    check: Callable[[Path, str], Awaitable[_Result]],
) -> _Result:
    roots = await session.scalars(
        select(LibraryRoot.path).where(LibraryRoot.enabled.is_(True)).order_by(LibraryRoot.id)
    )
    targets = [(Path(root), "library_root") for root in roots]
    library = _coerce_pathlike(getattr(settings, "library_root", None))
    data = _coerce_pathlike(getattr(settings, "data_dir", None))
    if not targets and library:
        targets.append((library, "library_root"))
    if data:
        targets.append((data, "data_dir"))
    if not targets:
        targets.append((Path.cwd(), "working_directory"))

    volumes: dict[int | Path, _Result] = {}
    shared: set[int | Path] = set()
    for path, source in targets:
        device = await asyncio.to_thread(_device, path)
        key = device if device is not None else path
        if key in volumes:
            if source == "data_dir":
                shared.add(key)
            continue
        volumes[key] = await check(path, source)
    worst, guidance = max(volumes.values(), key=lambda pair: _STATUS_PRECEDENCE[pair[0].status])
    labels = {
        "library_root": "Library",
        "data_dir": "Data",
        "working_directory": "Working directory",
    }
    messages = []
    for key, (row, _) in volumes.items():
        label = "Library and data" if key in shared else labels[row.details["path_source"]]
        messages.append(f"{label}: {row.message}")
    return replace(
        worst,
        message="; ".join(messages),
        details={**worst.details, "volumes": [c.details for c, _ in volumes.values()]},
    ), guidance


def _scoped(result: _Result, scope: str) -> _Result:
    check, guidance = result
    return replace(
        check, message=f"{scope}: {check.message}", details={**check.details, "scope": scope}
    ), guidance


def _usage_status(percent: float) -> HealthStatus:
    if percent >= 95:
        return HealthStatus.UNHEALTHY
    return HealthStatus.DEGRADED if percent >= 80 else HealthStatus.HEALTHY


async def _cpu(
    scope: ResourceScope, sample: dict[str, Any], fallback: Callable[[], Awaitable[_Result]]
) -> _Result:
    if scope.cpu_usec is None or not scope.cpu_capacity:
        return _scoped(await fallback(), scope.shared)
    pct = sample.get("cpu_percent")
    if pct is None:
        # A short first reading avoids treating the host load as container usage.
        await asyncio.sleep(0.2)
        end = await asyncio.to_thread(read_scope)
        if (
            end.epoch != scope.epoch
            or end.cpu_usec is None
            or end.cpu_usec < scope.cpu_usec
            or end.at <= scope.at
            or end.cpu_capacity != scope.cpu_capacity
        ):
            return _scoped(await fallback(), scope.shared)
        pct = round(
            (end.cpu_usec - scope.cpu_usec) / (end.at - scope.at) / 10000 / scope.cpu_capacity, 1
        )
    status = _usage_status(pct)
    return (
        SubCheckOutcome(
            "cpu_load",
            "CPU load",
            status,
            f"Container: {pct:.1f}% of {scope.cpu_capacity:g} CPUs",
            details={"scope": "Container", "cpu_percent": pct, "cpu_capacity": scope.cpu_capacity},
        ),
        "Review CPU-heavy jobs and the container CPU limit."
        if status != HealthStatus.HEALTHY
        else "",
    )


async def _memory(scope: ResourceScope, fallback: Callable[[], Awaitable[_Result]]) -> _Result:
    used, limit = scope.working_set, scope.memory_limit
    if used is None or not limit:
        check, guidance = _scoped(await fallback(), scope.shared)
        if used is not None:
            check = replace(
                check,
                message=f"{check.message}. Container: {_size(used)}",
                details={**check.details, "container_bytes": used},
            )
        return check, guidance
    # Fixed host GiB floors would permanently penalize smaller containers.
    pct = used * 100 / limit
    status = _usage_status(pct)
    return (
        SubCheckOutcome(
            "memory_pressure",
            "Memory pressure",
            status,
            f"Container: {pct:.0f}% used ({_size(used)} of {_size(limit)})",
            details={
                "scope": "Container",
                "used_pct": round(pct, 1),
                "container_bytes": used,
                "available_gb": round(max(0, limit - used) / 1024**3, 2),
                "total_gb": round(limit / 1024**3, 2),
            },
        ),
        "Review memory-heavy jobs and the container memory limit."
        if status != HealthStatus.HEALTHY
        else "",
    )


async def check_system_cpu(
    *,
    cpu_count: Callable[[], Any],
    getloadavg: Callable[[], tuple[float, float, float]],
    cpu_percent: Callable[[float], Any],
    os_cpu_count: Callable[[], int | None],
) -> tuple[SubCheckOutcome, str]:
    """Measure sustained CPU pressure using normalized load when available."""
    try:
        raw_cpu_count = await asyncio.to_thread(cpu_count)
        cpu_count_value = int(raw_cpu_count or os_cpu_count() or 1)
        cpu_count_value = max(cpu_count_value, 1)
        load1, load5, _load15 = await asyncio.to_thread(getloadavg)
        normalized_load = float(load5) / cpu_count_value
        details = {
            "cpu_count": cpu_count_value,
            "load_1m": round(float(load1), 2),
            "load_5m": round(float(load5), 2),
            "normalized_load": round(normalized_load, 2),
        }
        if normalized_load >= _SYSTEM_CPU_LOAD_UNHEALTHY:
            return (
                SubCheckOutcome(
                    check_name="cpu_load",
                    name="CPU load",
                    status=HealthStatus.UNHEALTHY,
                    message=f"{normalized_load:.2f} load/core (5m avg, {cpu_count_value} cores)",
                    details=details,
                ),
                (
                    "CPU load is saturating available cores. Check for runaway jobs "
                    "or reduce concurrent workload."
                ),
            )
        if normalized_load >= _SYSTEM_CPU_LOAD_DEGRADED:
            return (
                SubCheckOutcome(
                    check_name="cpu_load",
                    name="CPU load",
                    status=HealthStatus.DEGRADED,
                    message=f"{normalized_load:.2f} load/core (5m avg, {cpu_count_value} cores)",
                    details=details,
                ),
                "CPU load is elevated. Monitor background jobs and host contention.",
            )
        return (
            SubCheckOutcome(
                check_name="cpu_load",
                name="CPU load",
                status=HealthStatus.HEALTHY,
                message=f"{normalized_load:.2f} load/core (5m avg, {cpu_count_value} cores)",
                details=details,
            ),
            "",
        )
    except (AttributeError, OSError):
        try:
            cpu_pct = float(await asyncio.to_thread(cpu_percent, 0.1))
        except OSError as exc:
            return (
                SubCheckOutcome(
                    check_name="cpu_load",
                    name="CPU load",
                    status=HealthStatus.UNHEALTHY,
                    message=f"Cannot read CPU load ({exc})",
                ),
                "Host CPU telemetry is unavailable. Check host permissions and psutil support.",
            )
        cpu_percent_details: dict[str, Any] = {
            "cpu_percent": round(cpu_pct, 1),
            "sample": "instant",
        }
        if cpu_pct >= 95:
            status = HealthStatus.UNHEALTHY
            guidance = (
                "CPU usage is critically high. Check for runaway jobs or reduce "
                "concurrent workload."
            )
        elif cpu_pct >= 80:
            status = HealthStatus.DEGRADED
            guidance = "CPU usage is elevated. Monitor host load and background jobs."
        else:
            status = HealthStatus.HEALTHY
            guidance = ""
        return (
            SubCheckOutcome(
                check_name="cpu_load",
                name="CPU load",
                status=status,
                message=f"{cpu_pct:.0f}% busy (instant sample)",
                details=cpu_percent_details,
            ),
            guidance,
        )


async def check_system_memory(
    *,
    virtual_memory: Callable[[], Any],
) -> tuple[SubCheckOutcome, str]:
    """Measure memory pressure using percent used and available RAM."""
    try:
        mem = await asyncio.to_thread(virtual_memory)
    except OSError as exc:
        return (
            SubCheckOutcome(
                check_name="memory_pressure",
                name="Memory pressure",
                status=HealthStatus.UNHEALTHY,
                message=f"Cannot read memory ({exc})",
            ),
            "Host memory telemetry is unavailable. Check host permissions and psutil support.",
        )

    mem_pct = float(mem.percent)
    avail_gb = mem.available / (1024**3)
    details = {
        "used_pct": round(mem_pct, 1),
        "available_gb": round(avail_gb, 1),
        "total_gb": round(mem.total / (1024**3), 1),
    }
    if mem_pct >= 95 or avail_gb < _SYSTEM_MEMORY_AVAILABLE_UNHEALTHY_GB:
        return (
            SubCheckOutcome(
                check_name="memory_pressure",
                name="Memory pressure",
                status=HealthStatus.UNHEALTHY,
                message=f"{mem_pct:.0f}% used ({avail_gb:.1f} GB available)",
                details=details,
            ),
            (
                "Available memory is critically low. Reduce memory-heavy work or "
                "increase host memory."
            ),
        )
    if mem_pct >= 80 or avail_gb < _SYSTEM_MEMORY_AVAILABLE_DEGRADED_GB:
        return (
            SubCheckOutcome(
                check_name="memory_pressure",
                name="Memory pressure",
                status=HealthStatus.DEGRADED,
                message=f"{mem_pct:.0f}% used ({avail_gb:.1f} GB available)",
                details=details,
            ),
            "Memory pressure is elevated. Monitor active jobs and consider freeing RAM.",
        )
    return (
        SubCheckOutcome(
            check_name="memory_pressure",
            name="Memory pressure",
            status=HealthStatus.HEALTHY,
            message=f"{mem_pct:.0f}% used ({avail_gb:.1f} GB available)",
            details=details,
        ),
        "",
    )


def _size(value: int) -> str:
    if value >= 1024**3:
        return f"{value / 1024**3:.1f} GiB"
    return f"{value / 1024**2:.1f}".removesuffix(".0") + " MiB"


def check_system_swap(
    scope: ResourceScope, swap: Any, sample: dict[str, Any], memory: HealthStatus
) -> _Result:
    """Occupancy is informational. Require paging and corroborating pressure."""
    local = scope.swap_used is not None
    label = "Container" if local else scope.shared
    details: dict[str, Any] = {"scope": label, "stalls_pct": scope.stalls}
    if swap is None and not local:
        return SubCheckOutcome(
            "swap_pressure",
            "Swap pressure",
            HealthStatus.UNKNOWN,
            "Swap measurements unavailable",
            details=details,
        ), ""
    used = scope.swap_used if scope.swap_used is not None else swap.used
    details["used_gb"] = round(used / 1024**3, 3)
    message = f"{label}: {_size(used)} in use"
    if swap is not None:
        prefix = "shared_" if local else ""
        details[prefix + "used_pct"] = round(swap.percent, 1)
        details[prefix + "total_gb"] = round(swap.total / 1024**3, 1)
        if swap.total <= 0 and not used:
            return SubCheckOutcome(
                "swap_pressure",
                "Swap pressure",
                HealthStatus.HEALTHY,
                f"{label}: Swap not configured",
                details=details,
            ), ""
        if local:
            message += f". {scope.shared}: {_size(swap.used)} in use"
    rate = sample.get("io_bytes_per_second")
    details["io_bytes_per_second"] = rate
    activity = "Paging"
    if rate is None and "growth_bytes_per_second" in sample:
        rate = sample["growth_bytes_per_second"]
        details["growth_bytes_per_second"] = rate
        activity = "Swap growth"
    status = HealthStatus.HEALTHY
    guidance = ""
    if rate is not None:
        message += f". {activity}: {rate / 1024:.1f} KiB/s"
        if "some" in scope.stalls:
            elevated = scope.stalls["some"] >= 1
            critical = scope.stalls.get("full", 0) >= 5
        else:
            critical = memory == HealthStatus.UNHEALTHY
            elevated = critical or memory == HealthStatus.DEGRADED
        if rate >= _SWAP_CRITICAL_BPS and critical:
            status = HealthStatus.UNHEALTHY
        elif rate >= _SWAP_WARNING_BPS and elevated:
            status = HealthStatus.DEGRADED
        if status != HealthStatus.HEALTHY:
            guidance = "Active paging and memory pressure detected. Review memory-heavy jobs."
    return SubCheckOutcome(
        "swap_pressure", "Swap pressure", status, message, details=details
    ), guidance


async def check_system_disk(
    disk_path: Path,
    *,
    path_source: str,
    disk_usage: Callable[[Path], Any],
) -> tuple[SubCheckOutcome, str]:
    """Measure host disk pressure for the active data path."""
    try:
        usage = await asyncio.to_thread(disk_usage, disk_path)
    except OSError as exc:
        return (
            SubCheckOutcome(
                check_name="disk_pressure",
                name="Disk pressure",
                status=HealthStatus.UNHEALTHY,
                message=f"Cannot read disk usage ({exc})",
                details={"path": str(disk_path), "path_source": path_source},
            ),
            "Disk usage could not be read. Check the data mount and host filesystem status.",
        )

    free_gb = usage.free / (1024**3)
    free_pct = (usage.free / usage.total) * 100 if usage.total else 0.0
    used_pct = (usage.used / usage.total) * 100 if usage.total else 0.0
    details = {
        "path": str(disk_path),
        "path_source": path_source,
        "free_gb": round(free_gb, 1),
        "free_pct": round(free_pct, 1),
        "used_pct": round(used_pct, 1),
        "total_gb": round(usage.total / (1024**3), 1),
    }
    if free_gb < _FS_FREE_UNHEALTHY_GB or free_pct < _FS_FREE_UNHEALTHY_PCT:
        return (
            SubCheckOutcome(
                check_name="disk_pressure",
                name="Disk pressure",
                status=HealthStatus.UNHEALTHY,
                message=f"{used_pct:.0f}% used ({free_gb:.1f} GB free)",
                details=details,
            ),
            (
                "Disk space is critically low on the active data volume. Free "
                "space immediately to avoid write failures."
            ),
        )
    if free_gb < _FS_FREE_DEGRADED_GB or free_pct < _FS_FREE_DEGRADED_PCT:
        return (
            SubCheckOutcome(
                check_name="disk_pressure",
                name="Disk pressure",
                status=HealthStatus.DEGRADED,
                message=f"{used_pct:.0f}% used ({free_gb:.1f} GB free)",
                details=details,
            ),
            (
                "Disk space is running low on the active data volume. Consider "
                "freeing space or expanding the volume."
            ),
        )
    return (
        SubCheckOutcome(
            check_name="disk_pressure",
            name="Disk pressure",
            status=HealthStatus.HEALTHY,
            message=f"{used_pct:.0f}% used ({free_gb:.1f} GB free)",
            details=details,
        ),
        "",
    )
