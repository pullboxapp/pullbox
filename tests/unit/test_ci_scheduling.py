"""Independent validation lanes must preserve all required CI evidence."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
TEST_JOBS = ("e2e", "e2e-firefox")
VERSIONS = ("3.12", "3.13", "3.14")
SHARDS = ["1", "2", "3", "4"]
PYTHON_GROUP_JOBS = tuple(f"test-python{version.replace('.', '')}-groups" for version in VERSIONS)
PYTHON_REQUIRED_JOBS = tuple(
    f"test-python{version.replace('.', '')}-required" for version in VERSIONS
)


def _jobs() -> dict:
    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]


def test_browser_groups_and_python_versions_are_independent_peers() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    jobs = workflow["jobs"]
    events = workflow.get("on", workflow.get(True))
    for browser, default, choices in (
        ("chromium", "3", ["3", "4"]),
        ("firefox", "3", ["3", "4", "5"]),
    ):
        workers = events["workflow_dispatch"]["inputs"].get(f"{browser}_workers", {})
        assert workers.get("type") == "choice", browser
        assert workers.get("default") == default, browser
        assert workers.get("options") == choices, browser
    assert workflow["env"]["E2E_WORKERS"] == "3"
    assert "E2E_WORKERS" not in jobs["e2e"]["env"]
    assert "e2e-firefox" in jobs, "Firefox must be scheduled independently of Chromium"
    assert jobs["e2e-firefox"]["needs"] == ["release_sync_check", "full_ci_check"]
    assert jobs["e2e"]["needs"] == ["release_sync_check", "full_ci_check"]
    assert jobs["e2e"]["strategy"]["matrix"]["include"] == [
        {"browser": "chromium", "group": group, "pytest_extra_args": ""} for group in range(1, 5)
    ]
    assert jobs["e2e-firefox"]["strategy"]["matrix"]["include"] == [
        {
            "browser": "firefox",
            "group": group,
            "pytest_extra_args": "--durations=25 --durations-min=1.0",
        }
        for group in range(1, 5)
    ]
    assert jobs["e2e-firefox"]["steps"] == jobs["e2e"]["steps"]
    assert jobs["e2e-firefox"]["env"] == jobs["e2e"]["env"]
    step = next(step for step in jobs["e2e"]["steps"] if step.get("name") == "Run E2E tests")
    assert step["env"] == {
        "E2E_WORKERS": (
            "${{ github.event_name == 'workflow_dispatch' && "
            "((matrix.browser == 'chromium' && inputs.chromium_workers) || "
            "(matrix.browser == 'firefox' && inputs.firefox_workers)) || '3' }}"
        )
    }


@pytest.mark.parametrize("job_name", (*TEST_JOBS, *PYTHON_GROUP_JOBS))
def test_split_jobs_keep_gates_routing_and_fail_closed_dependencies(job_name: str) -> None:
    jobs = _jobs()
    assert job_name in jobs
    job = jobs[job_name]
    assert job["if"] == (
        "needs.release_sync_check.outputs.is_sync != 'true' "
        "&& needs.full_ci_check.outputs.run_full == 'true'"
    )
    assert job["runs-on"] == jobs[PYTHON_GROUP_JOBS[0]]["runs-on"]
    assert job["permissions"] == {"contents": "read"}
    assert job["timeout-minutes"] == 30
    assert job["strategy"]["fail-fast"] is False
    assert not job.get("continue-on-error", False)
    assert all(not step.get("continue-on-error", False) for step in job["steps"])
    assert job["name"] == (
        "Test (Python ${{ matrix.python-version }}, group ${{ matrix.group }}/4)"
        if job_name.startswith("test")
        else "E2E Tests (${{ matrix.browser }}, group ${{ matrix.group }}/4)"
    )


def _run_gate(results: dict[str, str], *, sync: bool = False, full: bool = True) -> int:
    gate = _jobs()["ci-required"]
    assert gate["if"] == "always()"
    assert set(gate["needs"]) == {
        "release_sync_check",
        "full_ci_check",
        "quality-gate",
        "typecheck",
        "alembic-check",
        "accessibility",
        "e2e-coverage",
        *TEST_JOBS,
        *PYTHON_GROUP_JOBS,
        *PYTHON_REQUIRED_JOBS,
    }
    step = next(step for step in gate["steps"] if step.get("name") == "Verify required CI jobs")
    assert step["env"]["NEEDS_CONTEXT"] == "${{ toJson(needs) }}"
    env = os.environ | {
        "NEEDS_CONTEXT": json.dumps({key: {"result": results[key]} for key in gate["needs"]}),
        "RELEASE_SYNC_PR": str(sync).lower(),
        "RUN_FULL": str(full).lower(),
        "LABEL_REQUIRED": "false",
    }
    return subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    ).returncode


def _success_results() -> dict[str, str]:
    return {name: "success" for name in _jobs() if name != "ci-required"}


@pytest.mark.parametrize(
    "job_name", (*TEST_JOBS, *PYTHON_GROUP_JOBS, *PYTHON_REQUIRED_JOBS, "e2e-coverage")
)
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped"])
def test_required_gate_rejects_every_unsuccessful_test_lane(job_name: str, result: str) -> None:
    results = _success_results()
    results[job_name] = result
    assert _run_gate(results) == 1


def test_required_gate_accepts_all_successful_lanes() -> None:
    assert _run_gate(_success_results()) == 0


def test_preflight_does_not_replace_full_ci() -> None:
    results = _success_results() | dict.fromkeys(TEST_JOBS, "skipped")
    assert _run_gate(results, full=False) == 1


def test_validated_release_sync_still_allows_intentional_skips() -> None:
    results = dict.fromkeys(_success_results(), "skipped")
    results.update(release_sync_check="success", full_ci_check="success")
    assert _run_gate(results, sync=True, full=False) == 0


@pytest.mark.parametrize(("version", "threshold"), [("3.12", 0), ("3.13", 0), ("3.14", 90)])
def test_python_versions_share_four_shards_and_independent_aggregates(
    version: str, threshold: int
) -> None:
    jobs = _jobs()
    group_job = f"test-python{version.replace('.', '')}-groups"
    groups = jobs[group_job]
    aggregate = jobs[group_job.replace("-groups", "-required")]
    assert groups["steps"] == jobs[PYTHON_GROUP_JOBS[0]]["steps"]
    assert groups["strategy"] == {
        "fail-fast": False,
        "max-parallel": 2,
        "matrix": {"python-version": [version], "group": SHARDS},
    }
    assert aggregate["steps"] == jobs[PYTHON_REQUIRED_JOBS[0]]["steps"]
    assert aggregate["name"] == "Test (Python ${{ matrix.python-version }})"
    assert aggregate["needs"] == [*groups["needs"], group_job]
    assert aggregate["strategy"]["matrix"]["include"] == [
        {"python-version": version, "coverage_fail_under": threshold}
    ]
    assert aggregate["if"] == groups["if"]
    assert aggregate["permissions"] == {"contents": "read"}
    assert not aggregate.get("continue-on-error", False)


def test_python_checks_fresh_test_and_coverage_evidence() -> None:
    jobs = _jobs()
    groups = jobs[PYTHON_GROUP_JOBS[0]]
    aggregate = jobs[PYTHON_REQUIRED_JOBS[0]]
    group_steps = {step.get("name"): step for step in groups["steps"]}
    run = group_steps["Run Python group with coverage"]
    assert '--python-test-group "$PYTHON_TEST_GROUP"' in run["run"]
    assert "--cov=pullbox" in run["run"]
    assert "--ignore=tests/e2e" in run["run"]
    assert group_steps["Upload Python group evidence"]["with"] == {
        "overwrite": True,
        "name": "python-group-${{ matrix.python-version }}-${{ matrix.group }}",
        "path": "test-results/python-group",
        "if-no-files-found": "error",
        "retention-days": 30,
    }
    steps = {step.get("name"): step for step in aggregate["steps"]}
    download = steps["Download Python group evidence"]
    assert download["with"]["pattern"] == "python-group-${{ matrix.python-version }}-*"
    assert "run-id" not in download["with"]
    audit = steps["Verify Python group coverage"]["run"]
    assert "--collect-only" in audit and "--ignore=tests/e2e" in audit
    assert '"$GITHUB_SHA" --workers "$PYTEST_WORKERS"' in audit
    assert "python -m scripts.python_test_groups" in audit
    combine = steps["Combine Python coverage"]["run"]
    assert "python -m scripts.combine_python_group_coverage" in combine
    assert '--fail-under "$COVERAGE_FAIL_UNDER"' in combine
    assert "python -m scripts.merge_python_group_junit" in combine
    for job in (groups, aggregate):
        assert not any("actions/cache" in step.get("uses", "") for step in job["steps"])
