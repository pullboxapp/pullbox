"""Wait for a fresh install without accepting exited or unhealthy containers."""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit


def container_running(container: str, budget: float) -> bool:
    try:
        result = subprocess.run(
            [
                "docker",
                "inspect",
                "--type",
                "container",
                "--format",
                "{{.State.Running}}",
                container,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=budget,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError("Could not inspect the validation container") from error
    if result.returncode != 0:
        raise RuntimeError("Could not inspect the validation container")
    return result.stdout.strip() == "true"


def ping_healthy(origin: str, budget: float) -> bool:
    try:
        result = subprocess.run(
            [
                "curl",
                "--fail",
                "--silent",
                "--show-error",
                "--noproxy",
                "*",
                "--max-time",
                str(budget),
                "--max-filesize",
                "4096",
                origin.rstrip("/") + "/ping",
            ],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=budget,
        )
        if result.returncode != 0 or len(result.stdout) > 4096:
            return False
        payload = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return False
    return (
        isinstance(payload, dict)
        and payload.get("status") == "ok"
        and payload.get("service") == "pullbox"
    )


def wait_ready(container: str, origin: str, timeout: float = 120) -> None:
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port is None
        or not 1 <= parsed.port <= 65535
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Readiness requires an HTTP loopback origin")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", container):
        raise ValueError("Invalid validation container name")
    if not math.isfinite(timeout) or not 0 < timeout <= 120:
        raise ValueError("Startup timeout must be between zero and 120 seconds")
    started = time.monotonic()
    deadline = started + timeout
    while time.monotonic() < deadline:
        if not container_running(container, min(3, deadline - time.monotonic())):
            raise RuntimeError("Validation container exited before becoming healthy")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        healthy = ping_healthy(origin, min(3, remaining))
        if healthy and time.monotonic() < deadline:
            print(f"Container healthy after {time.monotonic() - started:.1f}s")
            return
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(1, remaining))
    raise RuntimeError(f"Container did not become healthy within {timeout:g} seconds")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--container", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--timeout", type=float, default=120)
    arguments = parser.parse_args()
    try:
        wait_ready(arguments.container, arguments.url, arguments.timeout)
    except (ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
