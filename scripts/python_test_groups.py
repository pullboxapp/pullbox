"""Partition the Python suite and verify independent collection evidence."""

from __future__ import annotations

import argparse
import json
import os
import re
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

import pytest

from scripts.ci_reuse_shadow import RELEASE_MODULES

GROUPS = (
    "release-contracts",
    "database-lifecycle",
    "metadata-identity-integration",
    "remaining-python",
)
DATABASE_PREFIXES = ("test_migration", "test_postgres", "test_database_migration")
INTEGRATION = PurePosixPath("tests/integration")
METADATA_IDENTITY = INTEGRATION / "metadata_identity"


def group_for_path(path: str) -> str:
    """Assign an exact release module or a repository-scoped integration group."""
    if path in RELEASE_MODULES:
        return "release-contracts"
    module = PurePosixPath(path)
    if module.parent == INTEGRATION and module.stem.startswith(DATABASE_PREFIXES):
        return "database-lifecycle"
    if METADATA_IDENTITY in module.parents:
        return "metadata-identity-integration"
    return "remaining-python"


def _module_for_nodeid(nodeid: str) -> str:
    module, separator, test = nodeid.partition("::")
    if (
        not separator
        or not test
        or not module.startswith("tests/")
        or not module.endswith(".py")
        or "\\" in module
        or any(piece in {"", ".", ".."} for piece in module.split("/"))
    ):
        raise ValueError("Invalid Python test node ID")
    return module


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--python-test-group", choices=GROUPS, default=None)
    parser.addoption("--python-selection-dir", default=None)


def pytest_configure(config: pytest.Config) -> None:
    group = config.getoption("python_test_group")
    if group is not None:
        # Explicit paths otherwise bypass pytest_ignore_collect.
        for arg in config.args:
            path = config.invocation_params.dir / arg.partition("::")[0]
            if path.suffix == ".py" and _out_of_group(path.resolve(), config, group):
                raise pytest.UsageError("Python collection includes an out-of-group test module")
    elif config.getoption("python_selection_dir") and (
        not config.getoption("collectonly")
        or config.getoption("numprocesses", 0)
        or config.getoption("keyword")
        or config.getoption("markexpr")
        or config.getoption("deselect")
    ):
        raise pytest.UsageError("Python baseline needs an unfiltered serial --collect-only run")


def _out_of_group(path: Path, config: pytest.Config, group: str) -> bool:
    try:
        relative = path.relative_to(config.rootpath)
    except ValueError:
        return False
    return relative.parts[:1] == ("tests",) and group_for_path(relative.as_posix()) != group


@pytest.hookimpl(tryfirst=True)
def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Exclude other test modules before pytest loads them for discovery."""
    group = config.getoption("python_test_group")
    if group is None or collection_path.suffix != ".py" or collection_path.name == "conftest.py":
        return None
    if not any(fnmatchcase(collection_path.name, glob) for glob in config.getini("python_files")):
        return None
    if _out_of_group(collection_path, config, group):
        return True
    return None


def pytest_collection_finish(session: pytest.Session) -> None:
    """Report exactly the tests selected by each full pytest worker collection."""
    config = session.config
    group = config.getoption("python_test_group")
    output = config.getoption("python_selection_dir")
    if group is None and output is None:
        return
    worker = getattr(config, "workerinput", {}).get("workerid", "master")
    if worker == "master" and config.getoption("numprocesses", 0):
        return
    nodeids = sorted(item.nodeid for item in session.items)
    if group is not None and any(
        group_for_path(_module_for_nodeid(nodeid)) != group for nodeid in nodeids
    ):
        raise pytest.UsageError("Python collection includes an out-of-group test module")
    if output is None:
        return
    sha = os.environ.get("GITHUB_SHA", "")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise pytest.UsageError("An exact source SHA is required for Python selection evidence")
    if not isinstance(worker, str) or not re.fullmatch(r"(?:master|gw[0-9]{1,3})", worker):
        raise pytest.UsageError("Invalid Python test worker")
    directory = Path(output)
    directory.mkdir(parents=True, exist_ok=True)
    name = group or "baseline"
    (directory / f"{name}-{worker}.json").write_text(
        json.dumps({"sha": sha, "group": name, "worker": worker, "selected_nodeids": nodeids}),
        encoding="utf-8",
    )


def _verified_parallel_baseline(directory: Path, sha: str) -> Path:
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not all(re.fullmatch(r"[1-9][0-9]*", field) for field in (run_id, attempt)):
        raise ValueError("Current workflow run and attempt are required for the parallel baseline")

    receipt = directory / "receipt.json"
    baseline = directory / "baseline-master.json"
    if directory.is_symlink() or any(
        path.is_symlink() or not path.is_file() for path in (receipt, baseline)
    ):
        raise ValueError("Missing or invalid parallel Python baseline")
    expected = json.loads(receipt.read_text(encoding="utf-8"))
    if (
        not isinstance(expected, dict)
        or set(expected) != {"run_id", "sha", "attempt"}
        or expected["run_id"] != run_id
        or expected["sha"] != sha
        or type(expected["attempt"]) is not int
        or not 1 <= expected["attempt"] <= int(attempt)
    ):
        raise ValueError("Invalid parallel Python baseline receipt")
    return baseline


def audit_reports(
    directory: Path, sha: str, workers: int, *, parallel_baseline: Path | None = None
) -> dict[str, object]:
    """Require same-commit worker inventories matching the independent full suite."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or type(workers) is not int or not 0 <= workers <= 64:
        raise ValueError("An exact source SHA and valid worker count are required")
    worker_ids = [f"gw{index}" for index in range(workers)] if workers else ["master"]
    expected_files = {
        f"{group}-{worker}.json": (group, worker) for group in GROUPS for worker in worker_ids
    }
    expected_files["baseline-master.json"] = ("baseline", "master")
    paths = sorted(directory.rglob("*.json"))
    if parallel_baseline is not None:
        paths.append(_verified_parallel_baseline(parallel_baseline, sha))
    records: dict[tuple[str, str], set[str]] = {}
    for path in paths:
        if path.name not in expected_files or path.is_symlink():
            raise ValueError("Unexpected Python selection evidence")
        key = expected_files[path.name]
        if key in records:
            raise ValueError("Duplicate Python selection evidence")
        report = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(report, dict)
            or set(report) != {"group", "worker", "sha", "selected_nodeids"}
            or report["sha"] != sha
            or (report["group"], report["worker"]) != key
        ):
            raise ValueError("Stale or invalid Python selection evidence")
        nodeids = report["selected_nodeids"]
        if (
            not isinstance(nodeids, list)
            or not nodeids
            or any(not isinstance(nodeid, str) for nodeid in nodeids)
            or len(nodeids) != len(set(nodeids))
        ):
            raise ValueError("Empty, malformed or duplicated Python collection")
        group, _ = key
        for nodeid in nodeids:
            owner = group_for_path(_module_for_nodeid(nodeid))
            if group != "baseline" and group != owner:
                raise ValueError("Wrong owner in Python group selection evidence")
        records[key] = set(nodeids)
    if records.keys() != set(expected_files.values()):
        raise ValueError("Independent full collection or required Python group worker is missing")

    baseline = records[("baseline", "master")]
    expected: dict[str, set[str]] = {group: set() for group in GROUPS}
    for nodeid in baseline:
        expected[group_for_path(_module_for_nodeid(nodeid))].add(nodeid)
    totals: dict[str, int] = {}
    for group in GROUPS:
        if any(records[(group, worker)] != expected[group] for worker in worker_ids):
            raise ValueError(f"Python worker collection for {group} differs from the full suite")
        totals[group] = len(expected[group])
    return {"sha": sha, "tests": len(baseline), "workers": workers, "groups": totals}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--parallel-baseline", type=Path)
    args = parser.parse_args()
    try:
        report = audit_reports(
            args.reports, args.sha, args.workers, parallel_baseline=args.parallel_baseline
        )
        print(json.dumps(report, sort_keys=True))
    except (ValueError, OSError) as error:
        parser.exit(1, f"Python selection audit failed: {error}\n")
