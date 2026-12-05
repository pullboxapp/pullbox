"""Deterministic four-group browser collection and coverage verification."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Generator

GROUP_COUNT = 4
ASSIGNMENTS = Path(__file__).resolve().parents[1] / ".github" / "e2e-groups.json"


def group_for_path(path: str, assignments: dict[str, int]) -> int:
    group = assignments.get(path)
    if group is None:
        group = int.from_bytes(hashlib.sha256(path.encode()).digest()[:8], "big") % GROUP_COUNT + 1
    if type(group) is not int or not 1 <= group <= GROUP_COUNT:
        raise ValueError("Invalid E2E group assignment")
    return group


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--e2e-group", type=int, choices=range(1, 5), default=None)
    parser.addoption("--e2e-selection-dir", default=None)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> Generator[None, None, None]:
    # Run after marker/keyword deselection, before xdist compares worker collections.
    yield
    group = config.getoption("e2e_group")
    output = config.getoption("e2e_selection_dir")
    if group is None and output is None:
        return
    assignments = json.loads(ASSIGNMENTS.read_text())
    if not isinstance(assignments, dict):
        raise pytest.UsageError("E2E group assignments must be a mapping")
    all_nodeids = sorted(item.nodeid for item in items)
    selected = [
        item
        for item in items
        if group is None or group_for_path(item.nodeid.split("::", 1)[0], assignments) == group
    ]
    selected_ids = {id(item) for item in selected}
    deselected = [item for item in items if id(item) not in selected_ids]
    if output:
        browsers = config.getoption("browser") or ["chromium"]
        if len(browsers) != 1:
            raise pytest.UsageError("Collect one browser at a time for E2E coverage evidence")
        worker = getattr(config, "workerinput", {}).get("workerid", "master")
        directory = Path(output)
        directory.mkdir(parents=True, exist_ok=True)
        report = directory / f"{browsers[0]}-{group or 0}-{worker}.json"
        report.write_text(
            json.dumps(
                {
                    "sha": os.environ.get("GITHUB_SHA", ""),
                    "browser": browsers[0],
                    "group": group or 0,
                    "all_nodeids": all_nodeids,
                    "selected_nodeids": sorted(item.nodeid for item in selected),
                }
            )
        )
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)


def audit_reports(directory: Path, sha: str) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("An exact source SHA is required")
    records: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for path in sorted(directory.rglob("*.json")):
        report = json.loads(path.read_text())
        if not isinstance(report, dict) or report.get("sha") != sha:
            raise ValueError("Stale or invalid E2E selection evidence")
        browser, group = report.get("browser"), report.get("group")
        if (
            not isinstance(browser, str)
            or browser not in {"chromium", "firefox"}
            or type(group) is not int
            or not 0 <= group <= 4
        ):
            raise ValueError("Unexpected browser or group")
        for field in ("all_nodeids", "selected_nodeids"):
            values = report.get(field)
            if (
                not isinstance(values, list)
                or not values
                or any(not isinstance(value, str) for value in values)
                or len(values) != len(set(values))
            ):
                raise ValueError("Empty, malformed or duplicated E2E collection")
        records.setdefault((browser, group), []).append(report)
    totals: dict[str, int] = {}
    for browser in ("chromium", "firefox"):
        baselines = records.get((browser, 0), [])
        if len(baselines) != 1:
            raise ValueError("Independent full collection is missing or duplicated")
        expected = set(baselines[0]["all_nodeids"])
        if set(baselines[0]["selected_nodeids"]) != expected:
            raise ValueError("Independent full collection was filtered")
        seen: set[str] = set()
        for group in range(1, 5):
            workers = records.get((browser, group), [])
            if not workers:
                raise ValueError("A required E2E group is missing")
            selected = set(workers[0]["selected_nodeids"])
            for report in workers:
                if (
                    set(report["all_nodeids"]) != expected
                    or set(report["selected_nodeids"]) != selected
                ):
                    raise ValueError("Worker collections disagree with the full suite")
            if seen & selected or not selected <= expected:
                raise ValueError("E2E groups overlap or include unexpected tests")
            seen.update(selected)
        if seen != expected:
            raise ValueError("E2E groups do not cover the complete suite")
        totals[browser] = len(expected)
    return {"groups": 8, "tests": totals, "sha": sha}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--sha", required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(audit_reports(args.reports, args.sha), sort_keys=True))
    except (ValueError, OSError) as error:
        parser.exit(1, f"E2E coverage verification failed: {error}\n")
