"""Report possible CI result reuse without consuming cached results."""

import argparse
import hashlib
import json
import math
import os
import platform
import subprocess
from importlib.metadata import distributions
from pathlib import Path
from typing import TypedDict
from xml.etree.ElementTree import Element

from defusedxml.ElementTree import parse

from scripts.merge_python_group_junit import DURATION_SEMANTICS
from scripts.merge_python_group_junit import GROUPS as EXECUTION_GROUPS

RELEASE_MODULES = (
    "tests/unit/test_container_readiness.py",
    "tests/unit/test_development_image_workflow.py",
    "tests/unit/test_edge_discord_notifications.py",
    "tests/unit/test_github_actions_security_contracts.py",
    "tests/unit/test_local_security_scan_contracts.py",
)
RELEASE_INPUTS = (
    ".github/workflows/docker-release.yml",
    "scripts/check_edge_discord_scope.sh",
    *RELEASE_MODULES,
)
GROUPS = ("whole-job", "release-contracts", "remaining-python")
RELEASE_CLASSES = tuple(path.removesuffix(".py").replace("/", ".") for path in RELEASE_MODULES)
SCHEMA = 2


class Timing(TypedDict):
    cases: int
    skipped: int
    test_seconds: float


def _inputs(tree: dict[str, bytes], group: str) -> dict[str, bytes]:
    # All known direct workflow readers belong to the release group, including
    # the module that globs workflow files. Mixed modules stay whole. Keep
    # shared code, fixtures, policies and other workflow files in both keys.
    if group == "remaining-python":
        return {path: entry for path, entry in tree.items() if path not in RELEASE_INPUTS}
    return tree


def compare_trees(previous: dict[str, bytes] | None, current: dict[str, bytes]) -> dict[str, str]:
    if previous is None:
        return dict.fromkeys(GROUPS, "baseline-unavailable")
    return {
        group: (
            "source-match-only"
            if _inputs(previous, group) == _inputs(current, group)
            else "source-changed"
        )
        for group in GROUPS
    }


def _seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("Invalid elapsed time in JUnit")
    return seconds


def _group_elapsed(suite: Element, elapsed: float) -> dict[str, float] | None:
    properties = suite.findall("properties/property")
    semantics = [p.get("value") for p in properties if p.get("name") == "duration_semantics"]
    suffix = ".pytest_elapsed_seconds"
    times: dict[str, float] = {}
    for prop in properties:
        name = prop.get("name", "")
        if not name.startswith("group.") or not name.endswith(suffix):
            continue
        group = name.removeprefix("group.").removesuffix(suffix)
        if group in times:
            raise ValueError(f"Duplicate group duration in JUnit: {group}")
        times[group] = _seconds(prop.get("value", ""))
    if not semantics and not times:
        return None
    if semantics != [DURATION_SEMANTICS] or set(times) != set(EXECUTION_GROUPS):
        raise ValueError("Expected labeled duration evidence for every Python execution group")
    # The aggregate pytest-compatible field is rounded to three decimal places.
    if not math.isclose(math.fsum(times.values()), elapsed, rel_tol=0, abs_tol=0.000501):
        raise ValueError("JUnit group durations disagree with the aggregate duration")
    return {group: times[group] for group in EXECUTION_GROUPS}


def _read_timings(path: Path) -> tuple[float, dict[str, Timing], dict[str, float] | None]:
    root = parse(path).getroot()
    suites = [] if root is None else root.findall("testsuite")
    if len(suites) != 1:
        raise ValueError("Expected a single pytest test suite")
    suite = suites[0]
    cases = suite.findall("testcase")
    if (
        len(cases) != int(suite.attrib["tests"])
        or int(suite.attrib["failures"])
        or int(suite.attrib["errors"])
    ):
        raise ValueError("Expected complete, successful pytest results")
    groups: dict[str, Timing] = {
        name: {"cases": 0, "skipped": 0, "test_seconds": 0.0} for name in GROUPS
    }
    seen_modules: set[str] = set()
    for case in cases:
        class_name = case.attrib["classname"]
        seconds = _seconds(case.attrib["time"])
        if case.find("failure") is not None or case.find("error") is not None:
            raise ValueError("Unexpected failed JUnit case")
        module = next(
            (
                name
                for name in RELEASE_CLASSES
                if class_name == name or class_name.startswith(f"{name}.")
            ),
            None,
        )
        if module is not None:
            seen_modules.add(module)
        group = "release-contracts" if module is not None else "remaining-python"
        for name in ("whole-job", group):
            groups[name]["cases"] += 1
            groups[name]["skipped"] += int(case.find("skipped") is not None)
            groups[name]["test_seconds"] += seconds
    if seen_modules != set(RELEASE_CLASSES) or not groups["remaining-python"]["cases"]:
        raise ValueError("The full suite did not include both measured groups")
    if groups["whole-job"]["skipped"] != int(suite.attrib["skipped"]):
        raise ValueError("JUnit skip count disagrees with observed cases")
    for timing in groups.values():
        timing["test_seconds"] = round(timing["test_seconds"], 3)
    elapsed = _seconds(suite.attrib["time"])
    return elapsed, groups, _group_elapsed(suite, elapsed)


def read_timings(path: Path) -> tuple[float | None, dict[str, Timing]]:
    """Return actual elapsed time when available and partition observed cases."""
    elapsed, groups, group_seconds = _read_timings(path)
    return elapsed if group_seconds is None else None, groups


def _git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL, timeout=15)


def _tree(rev: str) -> dict[str, bytes]:
    entries = _git("ls-tree", "-rz", "--full-tree", rev).split(b"\0")
    return {os.fsdecode(entry.split(b"\t", 1)[1]): entry for entry in entries if entry}


def _fingerprint(tree: dict[str, bytes], group: str) -> str:
    digest = hashlib.sha256(f"ci-reuse-shadow-v{SCHEMA}:{group}\0".encode())
    for _, entry in sorted(_inputs(tree, group).items()):
        digest.update(entry + b"\0")
    return digest.hexdigest()


def _runtime_snapshot() -> dict[str, object]:
    return {
        "implementation": platform.python_implementation(),
        "system": platform.system(),
        "architecture": platform.machine(),
        "kernel": platform.release(),
        "workers": int(os.environ["PYTEST_WORKERS"]),
        "coverage_core_requested": os.environ["PULLBOX_CI_COVERAGE_EXPECTED_CORE"],
        "packages": sorted(
            (name.lower(), distribution.version)
            for distribution in distributions()
            if (name := distribution.metadata.get("Name"))
        ),
    }


def main() -> None:
    """Emit diagnostic JSON and a human-readable workflow summary."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("junit", type=Path)
    parser.add_argument("--output", type=Path, default=Path("ci-reuse-shadow.json"))
    args = parser.parse_args()
    commit = _git("rev-parse", "HEAD").decode().strip()
    if commit != os.environ["GITHUB_SHA"]:
        raise ValueError("Shadow report must describe the tested checkout")
    try:
        base = _git("rev-parse", "--verify", "HEAD^1").decode().strip()
        previous = _tree(base)
    except subprocess.CalledProcessError:
        base, previous = None, None
    current = _tree(commit)
    elapsed, groups, group_seconds = _read_timings(args.junit)
    comparison = compare_trees(previous, current)
    # The grouped report is prepared on a separate runner, not the test runners.
    python = platform.python_version() if group_seconds is None else "3.13"
    report: dict[str, object] = {
        "schema": SCHEMA,
        "mode": "shadow-only",
        "reuse_enabled": False,
        "commit": commit,
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "source_comparison_commit": base,
        "prior_execution_verified": False,
        "release_contract_modules": RELEASE_MODULES,
        "release_only_tracked_inputs": RELEASE_INPUTS,
        "python": python,
        "runtime_snapshot": _runtime_snapshot() if group_seconds is None else None,
        "pytest_elapsed_seconds": elapsed if group_seconds is None else None,
        "groups": {
            name: {
                **groups[name],
                "tracked_source_sha256": _fingerprint(current, name),
                "source_comparison": comparison[name],
            }
            for name in GROUPS
        },
    }
    duration_summary = f"Full pytest suite elapsed: {elapsed:.2f}s. "
    if group_seconds is not None:
        report.update(
            duration_semantics=DURATION_SEMANTICS,
            group_elapsed_seconds_sum=elapsed,
            group_pytest_elapsed_seconds=group_seconds,
        )
        duration_summary = (
            f"Sum of group pytest elapsed times: {elapsed:.2f}s (not wall-clock). "
            "Use Actions job timestamps for wall-clock comparisons. "
        )
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
        output.write(
            f"### CI reuse shadow: Python {python}\n\n"
            f"{duration_summary}"
            "No prior pass was reused.\n\n"
            "| Scope | Cases | Skipped | Aggregate test seconds | Source comparison |\n"
            "| --- | ---: | ---: | ---: | --- |\n"
        )
        for name in GROUPS:
            timing = groups[name]
            output.write(
                f"| {name} | {timing['cases']} | {timing['skipped']} | "
                f"{timing['test_seconds']:.2f} | {comparison[name]} |\n"
            )
        if group_seconds is not None:
            output.write(
                "\n| Python 3.13 execution group | Pytest elapsed seconds |\n| --- | ---: |\n"
            )
            for name, seconds in group_seconds.items():
                output.write(f"| {name} | {seconds:.2f} |\n")
        output.write(
            "\nTest seconds sum parallel test durations; they are not wall-clock savings. "
            "A source match is not a verified pass; the comparison has no prior execution "
            "or environment evidence.\n"
        )


if __name__ == "__main__":
    main()
