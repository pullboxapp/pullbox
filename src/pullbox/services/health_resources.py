"""Read deployment-local counters without Docker access or a resident sampler."""

from __future__ import annotations

import os
import platform
from contextlib import suppress
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from time import monotonic
from typing import Any

import psutil

from pullbox.core.config_resolver import is_container_runtime


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return ""


def _number(value: str) -> int | None:
    return int(value) if value.isascii() and value.isdecimal() and len(value) <= 20 else None


def _counters(path: Path) -> dict[str, int]:
    result = {}
    for line in _read(path).splitlines():
        match line.split():
            case [key, raw] if (number := _number(raw)) is not None:
                result[key] = number
    return result


def _stalls(path: Path) -> dict[str, float]:
    """Sustained share of time stalled, not cumulative stalls since boot."""
    result = {}
    for line in _read(path).splitlines():
        if not line.strip():
            continue
        kind, *pairs = line.split()
        if kind not in {"some", "full"}:
            continue
        fields = dict(pair.split("=", 1) for pair in pairs if "=" in pair)
        try:
            values = [float(fields[key]) for key in ("avg60", "avg300")]
        except (ValueError, KeyError):
            continue
        if all(0 <= value <= 100 for value in values):
            result[kind] = min(values)
    return result


def page_size() -> int:
    return os.sysconf("SC_PAGE_SIZE")


@dataclass(frozen=True)
class ResourceScope:
    shared: str
    container: bool
    epoch: str
    at: float
    stalls: dict[str, float]
    cpu_capacity: float | None = None
    cpu_usec: int | None = None
    working_set: int | None = None
    memory_limit: int | None = None
    swap_used: int | None = None
    swap_io: int | None = None


def read_scope(root: Path = Path("/sys/fs/cgroup"), proc: Path = Path("/proc")) -> ResourceScope:
    container = is_container_runtime()
    boot = int(psutil.boot_time())
    if not container:
        return ResourceScope(
            "Host", False, f"host:{boot}", monotonic(), _stalls(proc / "pressure/memory")
        )

    shared = "Docker VM" if "linuxkit" in platform.release().lower() else "Shared Linux"
    group = root
    for line in _read(proc / "self/cgroup").splitlines():
        if line.startswith("0::"):
            candidate = root / line[3:].lstrip("/")
            if ".." not in candidate.parts and candidate.is_dir():
                group = candidate
            break
    try:
        identity = group.stat().st_ino
    except OSError:
        identity = 0
    capacity = float(os.cpu_count() or 1)
    affinity = getattr(os, "sched_getaffinity", None)
    if affinity:
        with suppress(OSError):
            capacity = float(len(affinity(0))) or capacity
    cpu = _counters(group / "cpu.stat").get("usage_usec")
    memory = _number(_read(group / "memory.current"))
    limit = _number(_read(group / "memory.max"))
    stats = _counters(group / "memory.stat")
    swap = _number(_read(group / "memory.swap.current"))
    for parent in (group, *group.parents):
        if not parent.is_relative_to(root):
            break
        quota = _read(parent / "cpu.max").split()
        if len(quota) == 2:
            maximum, period = map(_number, quota)
            if maximum and period:
                capacity = min(capacity, maximum / period)

    # Docker hosts with legacy v1 controller mounts have different units.
    if cpu is None:
        for folder in ("cpuacct", "cpu,cpuacct", "cpu"):
            usage = _number(_read(root / folder / "cpuacct.usage"))
            if usage is not None:
                cpu = usage // 1000
                break
        for folder in ("cpu", "cpu,cpuacct"):
            maximum = _number(_read(root / folder / "cpu.cfs_quota_us"))
            period = _number(_read(root / folder / "cpu.cfs_period_us"))
            if maximum and period:
                capacity = min(capacity, maximum / period)
    if memory is None:
        legacy = root / "memory"
        memory = _number(_read(legacy / "memory.usage_in_bytes"))
        limit = _number(_read(legacy / "memory.limit_in_bytes"))
        if limit and limit >= 2**60:
            limit = None
        stats = _counters(legacy / "memory.stat")
        swap = stats.get("total_swap", stats.get("swap"))
    inactive = stats.get("total_inactive_file", stats.get("inactive_file", 0))
    io_bytes = None
    if "pswpin" in stats and "pswpout" in stats:
        io_bytes = (stats["pswpin"] + stats["pswpout"]) * page_size()
    return ResourceScope(
        shared,
        True,
        f"container:{boot}:{identity}",
        monotonic(),
        _stalls(group / "memory.pressure"),
        cpu_capacity=capacity,
        cpu_usec=cpu,
        working_set=max(memory - inactive, 0) if memory is not None else None,
        memory_limit=limit,
        swap_used=swap,
        swap_io=io_bytes,
    )


def sample_rates(
    scope: ResourceScope, previous: dict[str, Any], swap_io: int | None
) -> dict[str, Any]:
    """Keep one baseline in the existing current health row across manual rechecks."""
    current: dict[str, Any] = {
        "epoch": scope.epoch,
        "at": scope.at,
        "cpu_usec": scope.cpu_usec,
        "capacity": scope.cpu_capacity,
        "swap_io": swap_io,
        "swap_used": scope.swap_used,
    }
    stamp = previous.get("at")
    if previous.get("epoch") != scope.epoch or not isinstance(stamp, int | float):
        return current
    elapsed = scope.at - stamp
    if not isfinite(elapsed) or elapsed < 0 or elapsed > 3600:
        return current
    for key in ("cpu_usec", "swap_io"):
        old = previous.get(key)
        if (old is None) != (current[key] is None):
            return current
        if current[key] is not None and (not isinstance(old, int) or current[key] < old):
            return current
    if previous.get("capacity") != scope.cpu_capacity:
        return current
    if elapsed < 60:
        return previous
    if swap_io is not None:
        current["io_bytes_per_second"] = round((swap_io - previous["swap_io"]) / elapsed)
    elif scope.swap_used is not None and isinstance(previous.get("swap_used"), int):
        # Older kernels expose occupancy but not per-container paging counters.
        growth = max(0, scope.swap_used - previous["swap_used"])
        current["growth_bytes_per_second"] = round(growth / elapsed)
    if scope.cpu_usec is not None and scope.cpu_capacity:
        used = (scope.cpu_usec - previous["cpu_usec"]) / 1_000_000
        current["cpu_percent"] = round(used * 100 / elapsed / scope.cpu_capacity, 1)
    return current
