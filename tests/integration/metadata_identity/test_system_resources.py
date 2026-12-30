"""Resource pressure follows the running deployment, not historical swap occupancy."""

from types import SimpleNamespace

import pytest

from pullbox.services import health_system_checks as checks
from pullbox.services.health_service import HealthService

GIB = 1024**3
MIB = 1024**2


@pytest.fixture
def system(tmp_path, monkeypatch):
    import shutil

    import psutil

    from pullbox.services import health_resources as resources

    group = tmp_path / "group"
    group.mkdir()
    (group / "cpu.max").write_text("max 100000")
    (group / "cpu.stat").write_text("usage_usec 5000000")
    (group / "memory.current").write_text(str(400 * MIB))
    (group / "memory.swap.current").write_text(str(43 * MIB))
    (group / "memory.stat").write_text("pswpin 100\npswpout 100\ninactive_file 0")
    (group / "memory.pressure").write_text("some avg60=0 avg300=0\nfull avg60=0 avg300=0")
    clock = [1000.0]
    ram = SimpleNamespace(total=16 * GIB, available=13 * GIB, percent=18.75)
    swap = SimpleNamespace(total=2 * GIB, used=558 * MIB, percent=27.3, sin=0, sout=0)
    disks = {tmp_path: 200, group: 100}
    monkeypatch.setattr(checks, "_device", lambda path: 1 if path == group else 2)
    monkeypatch.setattr(psutil, "virtual_memory", lambda: ram)
    monkeypatch.setattr(psutil, "swap_memory", lambda: swap)
    monkeypatch.setattr(psutil, "getloadavg", lambda: (0.0, 0.0, 0.0))
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda p: SimpleNamespace(
            free=disks[p] * GIB, total=400 * GIB, used=(400 - disks[p]) * GIB
        ),
    )
    monkeypatch.setattr(resources, "is_container_runtime", lambda: True)
    monkeypatch.setattr(resources, "monotonic", lambda: clock[0])
    monkeypatch.setattr(resources, "page_size", lambda: 4096)
    monkeypatch.setattr(checks, "read_scope", lambda: resources.read_scope(group, tmp_path))
    service = HealthService(SimpleNamespace(library_root=tmp_path, data_dir=group))
    return SimpleNamespace(
        service=service, group=group, clock=clock, ram=ram, swap=swap, disks=disks
    )


async def run(factory, system):
    async with factory.begin() as db:
        [result] = await system.service.run_check(db, "system")
    assert result.sub_checks, result.message
    return result, {row.check_name: row for row in result.sub_checks}


async def test_unlimited_container_and_separate_data_disk(identity_probe_db, system):
    _, factory, _ = identity_probe_db
    system.disks[system.group] = 2
    result, rows = await run(factory, system)
    assert result.status == "unhealthy"
    assert rows["disk_pressure"].details["path_source"] == "data_dir"
    assert "Data" in rows["disk_pressure"].message
    assert rows["memory_pressure"].details["available_gb"] == 13
    assert "43 MiB" in rows["swap_pressure"].message
    assert "Container" in rows["swap_pressure"].message
    assert rows["swap_pressure"].status == "healthy"
    assert rows["swap_pressure"].details["shared_used_pct"] == 27.3
    system.disks[system.group] = 100
    system.clock[0] += 900
    system.swap.sin += GIB  # Shared VM traffic is not attributed to this container.
    result, rows = await run(factory, system)
    assert result.status == "healthy"
    assert rows["swap_pressure"].details["io_bytes_per_second"] == 0


async def test_limited_container_and_fractional_cpu(identity_probe_db, system):
    _, factory, _ = identity_probe_db
    root = system.group
    (root / "cpu.max").write_text("50000 100000")
    (root / "memory.max").write_text(str(512 * MIB))
    (root / "memory.current").write_text(str(500 * MIB))
    (root / "memory.stat").write_text("inactive_file " + str(200 * MIB))
    _, rows = await run(factory, system)
    assert rows["memory_pressure"].status == "healthy"
    assert rows["memory_pressure"].details["used_pct"] == 58.6
    (root / "memory.stat").write_text("inactive_file 0")
    system.clock[0] += 900
    (root / "cpu.stat").write_text("usage_usec 410000000")
    _, rows = await run(factory, system)
    assert rows["memory_pressure"].status == "unhealthy"
    assert rows["cpu_load"].details["cpu_percent"] == 90
    assert rows["cpu_load"].status == "degraded"
    assert rows["swap_pressure"].status == "healthy"


@pytest.mark.parametrize(
    ("rate", "pressure", "expected"),
    [
        (0, 12, "healthy"),
        (128, 0, "healthy"),
        (128, 2, "degraded"),
        (2048, 8, "unhealthy"),
    ],
)
async def test_swap_requires_activity_and_pressure(
    identity_probe_db, system, rate, pressure, expected
):
    _, factory, _ = identity_probe_db
    group = system.group
    (group / "memory.pressure").write_text(
        f"some avg60={pressure} avg300={pressure}\nfull avg60={pressure} avg300={pressure}"
    )
    _, rows = await run(factory, system)
    assert rows["swap_pressure"].status == "healthy"
    system.clock[0] += 900
    (group / "memory.stat").write_text(f"pswpin {100 + rate * 900 // 4}\npswpout 100")
    result, rows = await run(factory, system)
    assert rows["swap_pressure"].status == expected
    assert result.status == expected
    # Refreshing immediately must not erase an active warning.
    system.clock[0] += 1
    _, rows = await run(factory, system)
    assert rows["swap_pressure"].status == expected
    # Counters can fall after a restart.
    system.clock[0] += 900
    (group / "memory.stat").write_text("pswpin 0\npswpout 0")
    _, rows = await run(factory, system)
    assert rows["swap_pressure"].status == "healthy"


async def test_native_without_pressure_counters(identity_probe_db, system, monkeypatch):
    from pullbox.services import health_resources as resources

    monkeypatch.setattr(resources, "is_container_runtime", lambda: False)
    _, factory, _ = identity_probe_db
    await run(factory, system)
    system.ram.available = GIB
    system.ram.percent = 93.75
    system.swap.sout += GIB
    system.clock[0] += 900
    _, rows = await run(factory, system)
    assert "Host" in rows["swap_pressure"].message
    assert rows["swap_pressure"].status == "degraded"
    system.clock[0] += 900
    _, rows = await run(factory, system)
    assert rows["swap_pressure"].status == "healthy"


async def test_legacy_container_measures_growth_not_shared_activity(identity_probe_db, system):
    _, factory, _ = identity_probe_db
    root = system.group
    for child in root.iterdir():
        child.unlink()
    memory = root / "memory"
    memory.mkdir()
    (memory / "memory.usage_in_bytes").write_text(str(900 * MIB))
    (memory / "memory.limit_in_bytes").write_text(str(GIB))
    stats = memory / "memory.stat"
    stats.write_text(f"total_swap {GIB}")
    _, rows = await run(factory, system)
    assert rows["memory_pressure"].status == "degraded"
    assert rows["swap_pressure"].status == "healthy"
    system.clock[0] += 900
    stats.write_text(f"total_swap {GIB + 100 * MIB}")
    _, rows = await run(factory, system)
    assert rows["swap_pressure"].status == "degraded"
    assert "growth" in rows["swap_pressure"].message
    system.clock[0] += 900
    stats.write_text(f"total_swap {GIB}")
    _, rows = await run(factory, system)
    assert rows["swap_pressure"].status == "healthy"


async def test_shared_disk_and_counter_reset(identity_probe_db, system, monkeypatch):
    from pullbox.services import health_resources as resources

    _, factory, _ = identity_probe_db
    monkeypatch.setattr(checks, "_device", lambda path: 5)
    (system.group / "memory.pressure").write_text("\nsome avg60=bad avg300=0\n")
    result, rows = await run(factory, system)
    assert result.status == "healthy"
    assert "Library and data" in rows["disk_pressure"].message
    assert len(rows["disk_pressure"].details["volumes"]) == 1
    system.clock[0] += 900
    monkeypatch.setattr(resources.psutil, "boot_time", lambda: 999)
    (system.group / "memory.stat").write_text("pswpin 9900000\npswpout 200")
    _, rows = await run(factory, system)
    assert rows["swap_pressure"].details["io_bytes_per_second"] is None
