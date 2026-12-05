"""The reuse pilot reports possibilities without authorizing a test skip."""

from pathlib import Path

import pytest
import yaml

from scripts import ci_reuse_shadow as shadow

ROOT = Path(__file__).resolve().parents[2]
RELEASE_TEST = "tests/unit/test_development_image_workflow.py"
APP_TEST = "tests/unit/test_reader_api.py"
WORKFLOW = ".github/workflows/docker-release.yml"
EDGE_SCOPE = "scripts/check_edge_discord_scope.sh"
RELEASE_DEPENDENT_MODULES = (
    "tests/unit/test_container_readiness.py",
    RELEASE_TEST,
    "tests/unit/test_edge_discord_notifications.py",
    "tests/unit/test_github_actions_security_contracts.py",
    "tests/unit/test_local_security_scan_contracts.py",
)


def test_group_projection_distinguishes_release_test_edits() -> None:
    previous = {RELEASE_TEST: b"before", APP_TEST: b"same", WORKFLOW: b"same"}
    current = previous | {RELEASE_TEST: b"after"}
    assert shadow.compare_trees(previous, current) == {
        "whole-job": "source-changed",
        "release-contracts": "source-changed",
        "remaining-python": "source-match-only",
    }


@pytest.mark.parametrize("path", [WORKFLOW, EDGE_SCOPE, *RELEASE_DEPENDENT_MODULES])
def test_audited_release_paths_only_invalidate_whole_job_and_release_group(path: str) -> None:
    assert shadow.compare_trees({path: b"before"}, {path: b"after"}) == {
        "whole-job": "source-changed",
        "release-contracts": "source-changed",
        "remaining-python": "source-match-only",
    }


def test_named_release_group_contains_audited_workflow_readers() -> None:
    assert shadow.RELEASE_MODULES == RELEASE_DEPENDENT_MODULES
    unclassified = []
    release_filenames = (Path(WORKFLOW).name, Path(EDGE_SCOPE).name)
    for path in (ROOT / "tests").rglob("*.py"):
        relative = path.relative_to(ROOT)
        if (
            path == Path(__file__)
            or relative.parts[:2] == ("tests", "e2e")
            or relative.as_posix() in RELEASE_DEPENDENT_MODULES
        ):
            continue
        text = path.read_text(encoding="utf-8")
        if any(name in text for name in release_filenames):
            unclassified.append(relative.as_posix())
    assert not unclassified, f"Audit additional release dependency: {sorted(unclassified)}"


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".github/workflows/docker-validate.yml",
        ".github/scripts/setup-runner-venv.sh",
        ".grype-ci.yaml",
        "scripts/wait_container_ready.py",
        "src/pullbox/edge_discord_notifications.py",
        "tests/conftest.py",
        "pyproject.toml",
    ],
)
def test_shared_inputs_invalidate_all_groups(path: str) -> None:
    assert set(shadow.compare_trees({path: b"old"}, {path: b"new"}).values()) == {"source-changed"}


def test_removed_or_added_test_invalidates_whole_and_remaining() -> None:
    assert set(shadow.compare_trees({}, {APP_TEST: b"new"}).values()) == {"source-changed"}
    assert set(shadow.compare_trees({APP_TEST: b"old"}, {}).values()) == {"source-changed"}


def test_no_baseline_cannot_show_a_match() -> None:
    assert set(shadow.compare_trees(None, {APP_TEST: b"new"}).values()) == {"baseline-unavailable"}


def test_junit_reports_worker_time_and_wall_time_without_claiming_savings(tmp_path: Path) -> None:
    report = tmp_path / "test-results.xml"
    cases = "".join(
        f'<testcase classname="{_classname(path)}" name="test_contract[a]" time="3.0"/>'
        for path in RELEASE_DEPENDENT_MODULES
    )
    report.write_text(
        '<testsuites><testsuite time="5.0" tests="6" errors="0" failures="0" skipped="1">'
        f"{cases}"
        '<testcase classname="tests.unit.test_reader_api" name="test_api" time="1.0"><skipped/>'
        "</testcase></testsuite></testsuites>",
        encoding="utf-8",
    )
    elapsed, groups = shadow.read_timings(report)
    assert elapsed == 5.0
    assert groups == {
        "whole-job": {"cases": 6, "skipped": 1, "test_seconds": 16.0},
        "release-contracts": {"cases": 5, "skipped": 0, "test_seconds": 15.0},
        "remaining-python": {"cases": 1, "skipped": 1, "test_seconds": 1.0},
    }


def _classname(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".")


@pytest.mark.parametrize(
    "case",
    [
        '<testcase classname="tests.unit.test_development_image_workflow" name="x" time="NaN"/>',
        '<testcase classname="tests.unit.test_development_image_workflow" name="x" time="1">'
        "<failure/></testcase>",
        '<testcase classname="tests.unit.test_reader_api" name="x" time="1"/>',
    ],
)
def test_incomplete_failed_or_invalid_junit_is_not_a_measurement(tmp_path: Path, case: str) -> None:
    report = tmp_path / "test-results.xml"
    other_contracts = "".join(
        f'<testcase classname="{_classname(path)}" name="test_contract" time="1"/>'
        for path in RELEASE_DEPENDENT_MODULES
        if path != RELEASE_TEST
    )
    report.write_text(
        '<testsuites><testsuite time="5.0" tests="6" errors="0" failures="0" skipped="0">'
        f"{other_contracts}"
        '<testcase classname="tests.unit.test_reader_api" name="z" time="1"/>'
        f"{case}</testsuite></testsuites>",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        shadow.read_timings(report)


def test_measurement_follows_full_required_python_run() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    for job_name in ("test", "test-production"):
        steps = jobs[job_name]["steps"]
        run = next(step for step in steps if step.get("name") == "Run tests with coverage")
        measure = next(step for step in steps if step.get("name") == "Measure CI reuse candidates")
        assert "--ignore=tests/e2e" in run["run"]
        assert '-n "${PYTEST_WORKERS}"' in run["run"]
        assert "--cov-fail-under" in run["run"]
        assert "if" not in run
        assert "if" in measure and measure["if"] == "success()"
        assert steps.index(run) < steps.index(measure)
        assert "scripts.ci_reuse_shadow" in measure["run"]
        assert "test-results.xml" in measure["run"]
        assert not run.get("continue-on-error")
    assert jobs["test-production"]["strategy"]["matrix"]["include"][0]["coverage_fail_under"] == 90
