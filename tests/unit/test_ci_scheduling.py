"""Independent validation lanes must preserve all required CI evidence."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
TEST_JOBS = ("test", "test-production", "e2e", "e2e-firefox")
PY313_JOBS = ("test-python313-groups", "test-python313-required")
PY313_GROUPS = (
    "release-contracts",
    "database-lifecycle",
    "metadata-identity-integration",
    "remaining-python",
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
    assert "test-production" in jobs, "Production Python needs an independent completion signal"
    assert "e2e-firefox" in jobs, "Firefox must be scheduled independently of Chromium"
    assert jobs["e2e-firefox"]["needs"] == ["release_sync_check", "full_ci_check"]
    assert jobs["e2e"]["needs"] == ["release_sync_check", "full_ci_check"]
    assert jobs["test-production"]["needs"] == jobs["test"]["needs"]
    assert "test" not in jobs["test-production"]["needs"]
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


@pytest.mark.parametrize("job_name", TEST_JOBS)
def test_split_jobs_keep_gates_routing_and_fail_closed_dependencies(job_name: str) -> None:
    jobs = _jobs()
    assert job_name in jobs
    job = jobs[job_name]
    assert job["if"] == (
        "needs.release_sync_check.outputs.is_sync != 'true' "
        "&& needs.full_ci_check.outputs.run_full == 'true'"
    )
    if job_name != "test":
        assert job["runs-on"] == jobs["test-production"]["runs-on"]
    assert job["permissions"] == {"contents": "read"}
    assert job["timeout-minutes"] == 30
    assert job["strategy"]["fail-fast"] is False
    assert not job.get("continue-on-error", False)
    assert all(not step.get("continue-on-error", False) for step in job["steps"])
    assert job["name"] == (
        "Test (Python ${{ matrix.python-version }})"
        if job_name.startswith("test")
        else "E2E Tests (${{ matrix.browser }}, group ${{ matrix.group }}/4)"
    )


def test_python312_runner_comparison_is_limited_to_the_experiment() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    inputs = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]
    assert inputs["python312_experiment_runner"] == {
        "description": "Python 3.12 runner for the non-publishing comparison branch",
        "required": False,
        "type": "choice",
        "default": "self-hosted",
        "options": ["self-hosted", "hosted"],
    }
    scope = (
        "github.event_name == 'workflow_dispatch' && "
        "github.ref == 'refs/heads/feature/ci-python312-hosted-comparison'"
    )
    jobs = workflow["jobs"]
    probe = f"({scope} && inputs.python312_experiment_runner == 'hosted') || "
    default_route = jobs["test-production"]["runs-on"]
    assert jobs["test"]["runs-on"] == default_route.replace("fromJSON((", f"fromJSON(({probe}", 1)

    steps = jobs["test"]["steps"]
    assert steps == jobs["test-production"]["steps"]
    python_setup = next(
        step for step in steps if str(step.get("uses", "")).startswith("actions/setup-python@")
    )
    venv_setup = next(step for step in steps if step.get("name") == "Setup runner-local venv")
    python312_scope = f"matrix.python-version == '3.12' && {scope}"
    assert python_setup["with"]["python-version"] == (
        "${{ " + python312_scope + " && '3.12.13' || matrix.python-version }}"
    )
    assert venv_setup["env"]["PIP_CONSTRAINT"] == (
        "${{ " + python312_scope + " && '.github/ci-python312-experiment-constraints.txt' || '' }}"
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
        *PY313_JOBS,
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


@pytest.mark.parametrize("job_name", (*TEST_JOBS, *PY313_JOBS, "e2e-coverage"))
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


def test_only_python313_is_split_and_preserves_required_aggregate() -> None:
    jobs = _jobs()
    groups, aggregate = (jobs[job] for job in PY313_JOBS)
    assert jobs["test"]["strategy"]["matrix"]["include"] == [
        {"python-version": "3.12", "coverage_fail_under": 0}
    ]
    assert jobs["test-production"]["strategy"]["matrix"]["include"] == [
        {"python-version": "3.14", "coverage_fail_under": 90}
    ]
    assert jobs["test"]["steps"] == jobs["test-production"]["steps"]
    assert groups["name"] == "Test (Python 3.13, ${{ matrix.group }})"
    assert groups["strategy"] == {
        "fail-fast": False,
        "max-parallel": 2,
        "matrix": {"include": [{"group": group} for group in PY313_GROUPS]},
    }
    assert groups["needs"] == jobs["test"]["needs"]
    assert groups["runs-on"] == jobs["test-production"]["runs-on"]
    assert aggregate["name"] == "Test (Python 3.13)"
    assert aggregate["needs"] == [*groups["needs"], PY313_JOBS[0]]
    for job in (groups, aggregate):
        assert job["if"] == jobs["test"]["if"]
        assert job["permissions"] == {"contents": "read"}
        assert not job.get("continue-on-error", False)
        assert all(not step.get("continue-on-error", False) for step in job["steps"])


def test_python313_checks_fresh_test_and_coverage_evidence() -> None:
    jobs = _jobs()
    groups, aggregate = (jobs[job] for job in PY313_JOBS)
    group_steps = {step.get("name"): step for step in groups["steps"]}
    run = group_steps["Run Python 3.13 group with coverage"]
    assert run["env"]["PYTEST_WORKERS"] == "3"
    assert '--python-test-group "$PYTHON_TEST_GROUP"' in run["run"]
    assert "--cov=pullbox" in run["run"]
    assert "--ignore=tests/e2e" in run["run"]
    assert group_steps["Upload Python 3.13 group evidence"]["with"] == {
        "overwrite": True,
        "name": "py313-group-${{ matrix.group }}",
        "path": "test-results/py313-group",
        "if-no-files-found": "error",
        "retention-days": 30,
    }
    steps = {step.get("name"): step for step in aggregate["steps"]}
    audit = steps["Verify Python 3.13 group coverage"]["run"]
    assert "--collect-only" in audit and "--ignore=tests/e2e" in audit
    assert '"$GITHUB_SHA" --workers 3' in audit
    assert "python -m scripts.python_test_groups" in audit
    combine = steps["Combine Python 3.13 coverage"]["run"]
    assert "python -m scripts.combine_python_group_coverage" in combine
    assert "python -m scripts.merge_python_group_junit" in combine
    for job in (groups, aggregate):
        assert not any("actions/cache" in step.get("uses", "") for step in job["steps"])
