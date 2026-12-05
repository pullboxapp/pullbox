"""Cold migrations may take time; exited or unhealthy images must still fail."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def readiness() -> ModuleType:
    path = ROOT / "scripts/wait_container_ready.py"
    assert path.exists(), "Docker readiness needs a bounded, fail-closed shared wait"
    spec = importlib.util.spec_from_file_location("readiness", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, readiness: ModuleType) -> list[float]:
    elapsed = [0.0]
    monkeypatch.setattr(readiness.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(
        readiness.time, "sleep", lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)
    )
    return elapsed


def test_cold_migrations_can_finish_after_thirty_seconds(
    monkeypatch: pytest.MonkeyPatch, readiness: ModuleType, clock: list[float]
) -> None:
    monkeypatch.setattr(readiness, "container_running", lambda *_args: True)
    monkeypatch.setattr(readiness, "ping_healthy", lambda *_args: clock[0] >= 45)
    readiness.wait_ready("pullbox-validate", "http://127.0.0.1:12345")
    assert clock[0] == 45


@pytest.mark.parametrize("running", [True, False])
def test_unhealthy_or_exited_container_never_passes(
    monkeypatch: pytest.MonkeyPatch, readiness: ModuleType, clock: list[float], running: bool
) -> None:
    monkeypatch.setattr(readiness, "container_running", lambda *_args: running)
    monkeypatch.setattr(readiness, "ping_healthy", lambda *_args: False)
    with pytest.raises(RuntimeError):
        readiness.wait_ready("pullbox-validate", "http://127.0.0.1:12345")
    assert clock[0] == (120 if running else 0)


def test_late_response_cannot_cross_the_deadline(
    monkeypatch: pytest.MonkeyPatch, readiness: ModuleType, clock: list[float]
) -> None:
    monkeypatch.setattr(readiness, "container_running", lambda *_args: True)

    def slow_response(*_args: object) -> bool:
        clock[0] = 121
        return True

    monkeypatch.setattr(readiness, "ping_healthy", slow_response)
    with pytest.raises(RuntimeError):
        readiness.wait_ready("pullbox-validate", "http://127.0.0.1:12345")


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:1",
        "http://example.com:80",
        "http://x@127.0.0.1:1",
        "http://127.0.0.1:1/wrong",
        "http://127.0.0.1:0",
    ],
)
def test_wait_cannot_probe_non_loopback_or_ambiguous_origins(
    readiness: ModuleType, url: str
) -> None:
    with pytest.raises(ValueError):
        readiness.wait_ready("pullbox-validate", url)


def test_all_image_workflows_share_the_blocking_readiness_helper() -> None:
    for name in ("docker-validate.yml", "docker-release.yml", "docker-release-benchmark.yml"):
        workflow = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
        steps = [
            step
            for job in workflow["jobs"].values()
            for step in job.get("steps", [])
            if step.get("name") == "Wait for healthy"
        ]
        assert steps
        for step in steps:
            assert "python3 scripts/wait_container_ready.py" in step["run"]
            assert "--timeout 120" in step["run"]
            assert not step.get("continue-on-error", False)


@pytest.mark.parametrize(
    ("body", "status", "healthy"),
    [
        ('{"status":"ok","service":"pullbox"}', 0, True),
        ('{"status":"ok","service":"other"}', 0, False),
        ('{"status":"error","service":"pullbox"}', 0, False),
        ("not json", 0, False),
        ("[]", 0, False),
        ("x" * 4097, 0, False),
        ('{"status":"ok","service":"pullbox"}', 22, False),
    ],
)
def test_probe_requires_a_real_bounded_health_response(
    monkeypatch: pytest.MonkeyPatch, readiness: ModuleType, body: str, status: int, healthy: bool
) -> None:
    def curl(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command[0] == "curl" and "--fail" in command
        assert command[command.index("--max-time") + 1] == "2.5"
        assert command[command.index("--max-filesize") + 1] == "4096"
        assert kwargs["timeout"] == 2.5
        return subprocess.CompletedProcess(command, status, stdout=body, stderr="")

    monkeypatch.setattr(readiness.subprocess, "run", curl)
    assert readiness.ping_healthy("http://127.0.0.1:1", 2.5) is healthy


def test_hanging_probe_cannot_hide_the_startup_deadline(
    monkeypatch: pytest.MonkeyPatch, readiness: ModuleType
) -> None:
    def hung(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired("curl", 2.5)

    monkeypatch.setattr(readiness.subprocess, "run", hung)
    assert readiness.ping_healthy("http://127.0.0.1:1", 2.5) is False


@pytest.mark.parametrize(
    ("status", "body", "running"),
    [(0, "true\n", True), (0, "false\n", False), (0, "unknown", False)],
)
def test_container_inspection_is_bounded_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch, readiness: ModuleType, status: int, body: str, running: bool
) -> None:
    def inspect(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command[:4] == ["docker", "inspect", "--type", "container"]
        assert command[-1] == "pullbox-validate"
        assert kwargs["timeout"] == 2.5
        return subprocess.CompletedProcess(command, status, stdout=body, stderr="")

    monkeypatch.setattr(readiness.subprocess, "run", inspect)
    assert readiness.container_running("pullbox-validate", 2.5) is running
