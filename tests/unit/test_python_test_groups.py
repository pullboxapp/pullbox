"""Test independent collection and the complete Python suite partition."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.python_test_groups import GROUPS, audit_reports, group_for_path

SHA = "a" * 40
ROOT = Path(__file__).resolve().parents[2]
MODULES: dict[str, str] = {}
for number in range(32):
    module = f"tests/integration/test_shard_probe_{number}.py"
    MODULES.setdefault(group_for_path(module), module)


def test_execution_layout_exposes_four_stable_numbered_shards() -> None:
    assert {group_for_path(f"tests/unit/test_future_{number}.py") for number in range(100)} == {
        "1",
        "2",
        "3",
        "4",
    }


def test_module_assignments_are_used_before_the_hash_fallback() -> None:
    from scripts.python_test_groups import ASSIGNMENTS

    layout = json.loads(ASSIGNMENTS.read_text())
    assert set(layout.values()) == set(GROUPS)
    assert all(path.startswith("tests/") and "/e2e/" not in path for path in layout)
    assert {path: group_for_path(path) for path in layout} == layout


def write_evidence(
    directory: Path,
    group: str,
    worker: str,
    nodeids: list[str],
    *,
    sha: str = SHA,
) -> Path:
    path = directory / f"{group}-{worker}.json"
    path.write_text(
        json.dumps({"group": group, "worker": worker, "sha": sha, "selected_nodeids": nodeids}),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def reports(tmp_path: Path) -> Path:
    all_ids: list[str] = []
    for group, module in MODULES.items():
        ids = [f"{module}::test_passes[one]", f"{module}::test_passes[two]"]
        all_ids.extend(ids)
        for worker in ("gw0", "gw1", "gw2"):
            write_evidence(tmp_path, group, worker, ids)
    write_evidence(tmp_path, "baseline", "master", all_ids)
    return tmp_path


def test_audit_accepts_exact_partition(reports: Path) -> None:
    assert audit_reports(reports, SHA, 3) == {
        "sha": SHA,
        "tests": 8,
        "workers": 3,
        "groups": dict.fromkeys(MODULES, 2),
    }


@pytest.mark.parametrize(
    "failure",
    [
        "absent-baseline",
        "missing-worker",
        "extra-worker",
        "extra-group",
        "duplicate-file",
        "duplicate-node",
        "empty",
        "wrong-sha",
        "workers-disagree",
        "missing-node",
        "extra-node",
        "wrong-owner",
        "unrecognized-schema",
    ],
)
def test_audit_rejects_incomplete_or_invalid_evidence(reports: Path, failure: str) -> None:
    group = "1"
    nodeids = [f"{MODULES[group]}::test_passes[{case}]" for case in ("one", "two")]
    report = reports / f"{group}-gw0.json"
    if failure == "absent-baseline":
        (reports / "baseline-master.json").unlink()
    elif failure == "missing-worker":
        report.unlink()
    elif failure == "extra-worker":
        write_evidence(reports, group, "gw3", nodeids)
    elif failure == "extra-group":
        write_evidence(reports, "surprise", "gw0", nodeids)
    elif failure == "duplicate-file":
        nested = reports / "duplicate"
        nested.mkdir()
        write_evidence(nested, group, "gw0", nodeids)
    elif failure == "duplicate-node":
        write_evidence(reports, group, "gw0", [*nodeids, nodeids[0]])
    elif failure == "empty":
        write_evidence(reports, group, "gw0", [])
    elif failure == "wrong-sha":
        write_evidence(reports, group, "gw0", nodeids, sha="b" * 40)
    elif failure == "workers-disagree":
        write_evidence(reports, group, "gw0", nodeids[:1])
    elif failure == "unrecognized-schema":
        report.write_text("[]", encoding="utf-8")
    else:
        if failure == "missing-node":
            nodeids.pop()
        elif failure == "extra-node":
            nodeids.append(f"{MODULES[group]}::test_not_in_baseline")
        else:
            nodeids[-1] = f"{MODULES['2']}::test_passes[one]"
        for worker in ("gw0", "gw1", "gw2"):
            write_evidence(reports, group, worker, nodeids)
    with pytest.raises(ValueError):
        audit_reports(reports, SHA, 3)


def _pytest(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        "PYTHONDONTWRITEBYTECODE": "1",
        "GITHUB_SHA": SHA,
    }
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "scripts.python_test_groups", *args],
        cwd=directory,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_group_skips_other_modules_before_import_and_preserves_fixtures(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    integration = tests / "integration"
    integration.mkdir(parents=True)
    (tmp_path / MODULES["2"]).write_text("raise RuntimeError('not this group')\n")
    (tests / "conftest.py").write_text(
        "import pytest\n@pytest.fixture\ndef shared_fixture():\n    return 42\n"
    )
    module = MODULES["1"]
    (tmp_path / module).write_text(
        "def test_selected(shared_fixture):\n    assert shared_fixture == 42\n"
    )
    output = tmp_path / "reports"
    result = _pytest(
        tmp_path,
        "-q",
        "-p",
        "xdist.plugin",
        "-n",
        "3",
        "--python-test-group",
        "1",
        "--python-selection-dir",
        str(output),
        "tests",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert {path.name for path in output.glob("*.json")} == {
        f"1-gw{index}.json" for index in range(3)
    }
    for path in output.glob("*.json"):
        assert json.loads(path.read_text())["selected_nodeids"] == [f"{module}::test_selected"]


def test_baseline_is_full_and_does_not_execute_tests(tmp_path: Path) -> None:
    for module in MODULES.values():
        path = tmp_path / module
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_does_not_run():\n    raise AssertionError('collection only')\n")
    output = tmp_path / "reports"
    result = _pytest(
        tmp_path, "-q", "--collect-only", "--python-selection-dir", str(output), "tests"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((output / "baseline-master.json").read_text())
    assert report == {
        "group": "baseline",
        "worker": "master",
        "sha": SHA,
        "selected_nodeids": sorted(f"{module}::test_does_not_run" for module in MODULES.values()),
    }


def test_explicit_wrong_group_path_is_rejected_before_import(tmp_path: Path) -> None:
    module = tmp_path / MODULES["2"]
    module.parent.mkdir(parents=True)
    module.write_text("raise RuntimeError('unexpected module import')\n")
    result = _pytest(tmp_path, "--python-test-group", "1", MODULES["2"])
    assert result.returncode == pytest.ExitCode.USAGE_ERROR
    assert "out-of-group" in result.stderr
    assert "unexpected module import" not in result.stdout + result.stderr


@pytest.mark.parametrize("options", [[], ["--collect-only", "-k", "selection"]])
def test_baseline_needs_unfiltered_collection(tmp_path: Path, options: list[str]) -> None:
    result = _pytest(tmp_path, "--python-selection-dir", "reports", *options)
    assert result.returncode == pytest.ExitCode.USAGE_ERROR
    assert "unfiltered serial --collect-only" in result.stderr
